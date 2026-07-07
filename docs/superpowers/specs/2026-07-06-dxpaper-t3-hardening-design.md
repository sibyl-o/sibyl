# dx-paper T3 — final hardening tier (design)

**Status:** approved scope (2026-07-06). Third and likely final tier of dx-paper remediation (T1 = watchdog + IPC self-heal #1212; T2 = HTTP deadlines + circuit breaker + zombie guard + prompt shutdown #1214).

**Goal:** close the last correctness/robustness gaps in the deployed Alpaca CSP-wheel engine — a stale-abandoned-cycle write hazard T2 introduced, kill-switch amnesia across restart, and blind trading on an unknown startup portfolio — plus one pure-DRY refactor.

**Architecture:** four independent changes, all OCaml/Async, scoped to the deployed path (no shared 5-command abstraction — panel rejected that as YAGNI). No systemd unit change; deploy = binary rebuild + restart.

**Tech stack:** OCaml, Jane Street Async, cohttp-async. Tests: Alcotest under `ocaml/test/`.

---

## Scope decisions (panel `panel_consult` 2026-07-06 + two grounding investigations)

- **INCLUDED:** #1 hoist transport wrapper, #3 targeted generation guard, #4 kill-switch restore, #5 pre-flight position check.
- **REJECTED (panel, 6/6):** decomposing the 5-way `on_cycle`/`on_checkpoint` across exchange commands — only the Alpaca command is deployed; kalshi/deribit unused; ibkr is a stub. Classic YAGNI. #3's guard goes directly in the shared trader loop / Alpaca command, not a new abstraction.
- **Investigation-driven reframes:** #3 was originally "graceful cycle-body timeout"; the callbacks turned out to be atomic file writes (safe) — the real hazard is T2's abandoned `run_strategy_cycle` deferred. #4/#5 semantics fall out of existing behavior (see each).

---

## Component #1 — Hoist the duplicated transport wrapper (pure DRY)

**Files:** new `ocaml/lib/exchange/http_request.ml` (+ `.mli`); modify `alpaca_rest.ml`, `kalshi_rest.ml`, `polymarket_rest.ml`.

**What:** the three transports carry a byte-identical `with_breaker` function and near-identical per-attempt block (`Monitor.try_with ~run:\`Now ~rest:\`Log (Clock.with_timeout (sec http_timeout_s) (cohttp-call + Body.to_string))` + the `retry_or_give_up` shape). Extract into ONE shared module.

**Design:** a small module exposing:
```
(* Guard a whole request through a breaker (one record per call). *)
val with_breaker :
  Circuit_breaker.t -> label:string -> now:(unit -> Core.Time_ns.t)
  -> (unit -> ('a, string) Result.t Async.Deferred.t)
  -> ('a, string) Result.t Async.Deferred.t
```
The per-attempt deadline+body-read differs slightly per transport (Alpaca has GET/POST/DELETE arms; Kalshi rebuilds signed headers per attempt; Polymarket has the empty-body `\`Assoc []` case) — so DO NOT force a single "do the HTTP" helper across all three. Hoist ONLY `with_breaker` (the truly-identical part) + a tiny `run_attempt_with_deadline` helper that wraps `Monitor.try_with (Clock.with_timeout … (f ()))` returning `[\`Result of _ | \`Timeout]` given a thunk `f` that does the transport-specific cohttp+body read. Each transport keeps its own method-arm/header glue but calls the shared helpers. Verify (with a mechanical diff) the three `with_breaker` copies are identical modulo the label before extracting — they are (T2 Task 6 made them so).

**Constraint:** behavior-preserving — the full Alpaca/Kalshi/Polymarket REST test suites are the regression guard; no test should change except to reference the new module if needed.

**Tests:** the shared `with_breaker`/deadline helper gets a focused unit test (mirror the existing `test_alpaca_breaker_wiring.ml` against the hoisted module); the transports rely on their existing suites.

---

## Component #3 — Targeted generation guard (abandoned-cycle stale-write hazard)

**Files:** `ocaml/lib/trading/trader.ml` (state + `run_with_strategy` loop + `run_strategy_cycle` execute site).

**The hazard (net-new finding):** T2's cycle `Clock.with_timeout (sec timeout_s) cycle_deferred` (`trader.ml:1180`) abandons `run_strategy_cycle` on timeout but Async does NOT cancel it. A slow-but-succeeding venue (each call ~20s, no breaker trip, ≥3 calls exceed the 60s cycle bound) leaves the abandoned cycle running; it can resolve LATE and **place orders / write state concurrently with the next cycle**. No generation/epoch guard exists anywhere (confirmed).

**Design (targeted — panel + operator choice):**
1. Add `mutable generation : int` to the trader `state` record (init 0 in `create_state`).
2. In the `run_with_strategy` loop, capture `let my_gen = state.generation in` BEFORE invoking the cycle. On the `\`Timeout` branch (`trader.ml:1182`), `state.generation <- state.generation + 1`.
3. Thread `~cycle_generation:my_gen` into `run_strategy_cycle`. Guard the HIGH-risk side effect — order placement — with a currency check. `run_strategy_cycle` executes signals via `execute_signal` (the site that calls `E.place_order`); wrap it:
```ocaml
(* Discard a stale order: this cycle was abandoned (timed out) and a newer
   cycle has already started; placing its orders now would double-trade. *)
if state.generation = cycle_generation
then (let%bind _ = execute_signal state sig_ in return ())
else (Option.iter logger ~f:(fun l ->
        Dx_log.log_event l ~level:Warn ~event:"stale_cycle_order_discarded"
          ~fields:[ "cycle_generation", `Int cycle_generation
                  ; "current_generation", `Int state.generation ]);
      return ())
```
Guard EACH `execute_signal` call site inside `run_strategy_cycle` (there may be more than one — the primary signal-execution loop and the reconciliation/fix path). Grep `execute_signal` within `run_strategy_cycle`'s body and guard each.

**Scope boundary (do NOT over-reach):** guard ONLY order placement (`execute_signal`). Do NOT thread the guard through every in-memory write (order_tracker/slippage/pnl/positions) — those are stale-data-corrected-next-cycle, not double-trade hazards, and guarding them all was explicitly rejected as too invasive. `on_cycle`/`on_checkpoint` run AFTER `with_timeout` returns, sequentially, and are NOT abandoned — they need no guard.

**Tests (`ocaml/test/test_cycle_timeout.ml`, extend):** drive a cycle that times out (reuse the `SlowPaper`/`slow_delay_s` mechanism), then let the abandoned deferred resolve after the generation has advanced, and assert an order placed by the stale cycle is DISCARDED (a `stale_cycle_order_discarded` observed / no order recorded for the stale generation). Assert a normal (non-timed-out) cycle still places its orders.

---

## Component #4 — Restore kill-switch across restart

**Files:** `ocaml/bin/main.ml` (`paper_alpaca_command` startup, ~after `build_trading_context` at `:1572`).

**The gap:** the kill-switch trips PROGRAMMATICALLY on the live service (daily-loss, drawdown, consecutive-error, IPC-halt, flash-crash, auth-fail — all enumerated). On the Alpaca path it is WRITE-ONLY: `on_checkpoint` saves `~kill_switch_state` (`main.ml:1690`) but `paper_alpaca_command` never loads a checkpoint / never calls `Kill_switch.restore_state`. So a programmatic trip silently clears on restart → resumes trading.

**Design (minimal — semantics fall out of existing behavior):**
1. After `build_trading_context` (which creates a fresh `ctx.kill_switch`), load the checkpoint at `ctx.checkpoint_path` and, if present, call `Kill_switch.restore_state ctx.kill_switch <snapshot>` — mirroring `paper_command:1089-1097` BUT WITHOUT the subsequent `Kill_switch.reset` that `paper_command:1104-1111` does. (paper_command deliberately resets for a "fresh session"; the deployed engine wants the trip STICKY.)
2. **No `graceful_shutdown` change.** Clean shutdown already writes `kill_switch_state = None` (`trader.ml:1426-1433` omits it), so: a clean operator `systemctl restart` (SIGTERM → graceful → checkpoint with None) → nothing to restore → **fresh start**; a CRASH / watchdog-kill (last write is a per-cycle checkpoint WITH the trip) → restart restores the trip → engine starts **halted-but-alive** (still `active`, cycles run + heartbeat/watchdog ping, but risk gate blocks trading). This "clean restart clears, crash preserves" semantic is exactly right and needs no new code beyond the restore hook. Document it prominently.
3. **Operator override:** an env flag `SIBYL_DX_RESET_KILLSWITCH=1` that skips the restore (starts fresh regardless) — a belt-and-suspenders escape hatch so a crash-loop-while-tripped can't wedge the operator. (The clean-restart path is the normal clear.)

**No brick risk:** a restored trip yields halted-but-alive (systemd sees `active`), not a failed unit — the engine runs, just doesn't trade, until cleared.

**Tests (`ocaml/test/test_checkpoint.ml` or a new `test_killswitch_restore.ml`):** a checkpoint whose `kill_switch_state` shows `killed=true` → after restore the switch reports killed; a checkpoint with `kill_switch_state=None` → switch stays fresh; `SIBYL_DX_RESET_KILLSWITCH=1` → skip restore even when the checkpoint shows killed. (Unit-test `Kill_switch.restore_state` + a small load-then-restore helper; do not require a live Alpaca.)

---

## Component #5 — Pre-flight startup position check

**Files:** `ocaml/bin/main.ml` (`paper_alpaca_command`, after the startup `get_positions` at `:1566`).

**The gap:** startup fetches positions but only PRINTS them (`:1587`); the CSP strategy IGNORES exchange positions entirely (`active_csps` starts empty, filled only from session fills) — so a pre-existing Alpaca position is invisible and the wheel trades as if flat. Since the wheel flattens on shutdown, a nonzero startup count is a genuine anomaly (crashed before flattening, or a manual UI trade).

**Design (trip-and-halt, not fatal-exit):** after the startup `get_positions`, if it returns a NON-EMPTY position list (and `SIBYL_DX_ALLOW_STARTUP_POSITIONS` is not set), **trip the kill-switch** with reason `"pre-flight: N unaccounted startup positions"` rather than `failwith`/`exit 1`. Rationale: a fatal exit under `Restart=always` crash-loops (exit 0 loops silently; non-zero flaps 5× to StartLimit) — whereas tripping the switch starts the engine halted-but-alive: `active`, observable in logs + the dashboard halt state, not trading, cohesive with #4 (which now persists the trip). The operator investigates (flatten / reconcile) and clears via a clean restart or `SIBYL_DX_ALLOW_STARTUP_POSITIONS=1`.
- Fail-open on a startup `get_positions` ERROR (→ `[]` → no trip): the fetch already goes through the T2-hardened transport (deadline + 3 retries + breaker); if it still fails the venue is down and the breaker will prevent trading anyway. Log the fetch failure loudly.
- "Unaccounted" = any non-empty position for the CSP wheel (it reconciles nothing at startup). Do NOT try to classify option-vs-equity-vs-absorbable — the wheel can account for none of them; the override handles legitimate cases.

**Tests (`ocaml/test/…`):** unit-test the decision as a pure helper `preflight_position_verdict : positions:_ list -> allow_override:bool -> [\`Ok | \`Trip of string]` — non-empty + no override → `\`Trip`; empty → `\`Ok`; non-empty + override → `\`Ok`. (Keep the Alpaca I/O out of the test; test the policy function.)

---

## Global Constraints

- Scoped to the DEPLOYED Alpaca path + the shared trader loop / transport lib. No 5-command abstraction. No systemd unit change (deploy = rebuild + restart).
- #3 guards ONLY order placement (`execute_signal`), not every write. `on_cycle`/`on_checkpoint` are not abandoned and get no guard.
- #4 adds NO `graceful_shutdown` change; the clean-restart-clears / crash-preserves semantic must be documented in code comments.
- New env flags: `SIBYL_DX_RESET_KILLSWITCH` (#4 escape hatch), `SIBYL_DX_ALLOW_STARTUP_POSITIONS` (#5 override). Both default OFF (safe).
- All policy decisions unit-tested as pure helpers (inject state; no live exchange).
- Preserve T1 (watchdog/`Monitor.try_with`) + T2 (transport deadline/breaker/zombie guard/interruptible sleep) behavior exactly.

## Testing strategy

Unit (Alcotest) per component; then full `dune build && dune test` exit 0 and `just pre-push` exit 0. Branch is OCaml-only → `dune test` is the full relevant CI mirror.

## Deploy (after merge)

Pure binary change. gmk: `git pull` → `cd ocaml && eval $(opam env) && dune build` → `systemctl --user restart sibyl-dx-paper`. Verify healthy cycles; a subsequent crash-while-tripped now restores the halt (test by observing, not forcing).

## Explicitly out of scope (documented for T4+, if ever)

5-way `on_cycle` decomposition (YAGNI until ≥2 exchanges deployed); full generation guard on all writes; restoring pnl/order_tracker continuity (YAGNI for paper); deleting the ibkr stub (housekeeping, not hardening).
