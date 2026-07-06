# Options-rail hardening — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development. Panel-review before merge.

**Goal:** Stop an "insufficient buying power" order rejection from halting the entire OCaml options paper book, and add a trade-starvation tripwire so a silently-dry strategy rail can't go unnoticed for days.

**Root cause (verified on gmk 2026-07-06):** The Alpaca paper account hit $0 options buying power (stale CSP orders reserving margin). Each dx-paper cycle tried an oversized cash-secured put (28,490 required), got a 403 tagged `[AUTH_FAILED]`, and `trader.ml:888` fed that into `Kill_switch.record_error`. After `max_consecutive_errors = 10` (`kill_switch.ml:37`) the switch tripped → every subsequent cycle returned `KILLED`, `signals_generated:0, orders_placed:0`. Zero fills → `options_trades.jsonl` never created → the sleeve→tournament→scoreboard rail starved. It looped silently for days.

**Architecture:** Two independent, surgical fixes. (1) OCaml: classify insufficient-funds as a skippable per-order economic condition — skip+warn, never count toward the kill-switch fault trip (the switch stays for drawdown/data faults). (2) Python: an observe-only tripwire that flags a paper loop placing 0 orders (or looping insufficient-funds) for > N cycles, surfaced read-only on the portal.

**Tech Stack:** OCaml (dune) for exchange/trader; Python for the monitoring tripwire. No new deps.

## Global Constraints
- **Do not weaken the kill switch for real faults.** Only insufficient-funds (an expected economic condition) is exempted from `record_error`. Timeouts, disconnects, genuine auth failures, and all other errors keep tripping the switch exactly as today.
- Fail-safe: if the insufficient-funds predicate is uncertain, treat the error as a fault (record it) — i.e. the predicate must be a NARROW, high-precision match, never a broad catch.
- The tripwire is **observe-only** (reads-never-mutates, off the order path, fail-soft) — mirror `monitoring/feature_starvation.py`.
- OCaml builds via `cd ocaml && eval $(opam env) && dune build && dune test`. CI's `ocaml` job is the arbiter.

---

### Task 1: OCaml — `is_insufficient_funds` classifier

**Files:** Modify `ocaml/lib/exchange/exchange_error.ml` (+ its `.mli` if one exists); Test `ocaml/test/` (add to the exchange-error test).

**Interfaces:**
- Produces: `val is_insufficient_funds : string -> bool` — true iff the error message denotes a broker "insufficient buying power / funds" rejection. NARROW match on Alpaca's wording (and Tradier's, for parity): substring `"insufficient"` AND (`"buying power"` OR `"buying_power"` OR `"funds"`). Case-insensitive via `String.lowercase`.

- [ ] Step 1: Write the failing dune test — assert `is_insufficient_funds "[AUTH_FAILED] Alpaca 403 ... insufficient options buying power ..."` is `true`; `is_insufficient_funds "[AUTH_FAILED] Not authenticated"` is `false`; `is_insufficient_funds "[RETRIABLE] Timeout"` is `false`.
- [ ] Step 2: `dune test` → fails (unbound value).
- [ ] Step 3: Implement:
```ocaml
(** True iff the error denotes a broker "insufficient buying power/funds"
    rejection — an EXPECTED per-order economic condition, NOT a system fault.
    Narrow, high-precision match: must not shadow genuine auth/other faults. *)
let is_insufficient_funds err =
  let e = String.lowercase err in
  String.is_substring e ~substring:"insufficient"
  && (String.is_substring e ~substring:"buying power"
      || String.is_substring e ~substring:"buying_power"
      || String.is_substring e ~substring:"funds")
```
Add to `.mli` if present.
- [ ] Step 4: `dune test` → passes.
- [ ] Step 5: Commit (`git -C <wt> commit -F-`), message `feat(ocaml): is_insufficient_funds error classifier`.

---

### Task 2: OCaml — skip insufficient-funds without tripping the kill switch

**Files:** Modify `ocaml/lib/trading/trader.ml` (the two `Kill_switch.record_error` sites at :888 and :1227); Test `ocaml/test/` (a trader-level or kill-switch-integration test).

**Interfaces:** Consumes `Exchange_error.is_insufficient_funds` (Task 1).

**Context:** at `trader.ml:887-891` the `Error e` branch currently does `Kill_switch.record_error`, `Metrics.record_error`, and appends `e` to `errors`. The :1227 site is a second order-error path (verify its exact shape when implementing).

- [ ] Step 1: Write a failing test: drive N=15 consecutive insufficient-funds order errors through the trader's order-result path (or the smallest unit that exercises the :888 branch) with a kill switch whose `max_consecutive_errors=10`; assert the switch is **NOT tripped** and each cycle still processes (book not halted). Contrast: 15 consecutive genuine faults (e.g. `[RETRIABLE] Timeout` or a `[FATAL]`) → switch IS tripped (guards against over-exemption).
- [ ] Step 2: `dune test` → fails (switch trips on insufficient-funds).
- [ ] Step 3: Implement at both :888 and :1227:
```ocaml
| Error e ->
  if Exchange_error.is_insufficient_funds e then
    (* Expected economic condition: this order is unaffordable right now.
       Skip it — do NOT count toward the kill-switch fault trip. The Python
       trade-starvation tripwire (separate) surfaces a persistently-dry loop. *)
    errors := (sprintf "SKIP insufficient_funds: %s" e) :: !errors
  else begin
    ignore (Sibyl_risk.Kill_switch.record_error kill_switch : Sibyl_risk.Kill_switch.event option);
    Option.iter metrics ~f:(fun m -> Sibyl_monitoring.Metrics.record_error m);
    errors := e :: !errors
  end;
  return ()
```
Apply the analogous guard at :1227 (match its real structure).
- [ ] Step 4: `dune test` → passes; `dune build` clean.
- [ ] Step 5: Commit `fix(ocaml): insufficient-funds is a skippable per-order condition, not a kill-switch fault`.

---

### Task 3: Python — trade-starvation tripwire

**Files:** Create `src/sibyl/monitoring/trade_starvation.py`; Test `tests/unit/monitoring/test_trade_starvation.py`; wire a read-only `/api/portal/trade-starvation` in `portal_routes.py` + `docs/api/portal_openapi.yaml` (OpenAPI-drift gate).

**Interfaces:**
- Produces: `check_trade_starvation(cycles: list[dict], *, min_cycles: int = 30, ...) -> StarvationVerdict` — pure, observe-only. Given recent paper-loop cycle records (each with `orders_placed`, `signals_generated`, `errors`), detect: (a) 0 orders placed across the last `min_cycles` cycles, or (b) ≥ threshold fraction of cycles whose errors contain an insufficient-funds/`KILLED`/AUTH_FAILED marker → `StarvationVerdict(starved=True, reason, n_cycles, last_order_cycle)`. Fail-soft: malformed input → `starved=False, reason="indeterminate"` (never raise; NOT on the order path).
- Read source: the dx-paper checkpoint / journal cycle log (`data/dx_paper_alpaca_checkpoint.json` + the structured cycle events). The tripwire reads the persisted cycle summaries; it does not touch trading state.

- [ ] Step 1: Write failing tests — starved (30 cycles of `orders_placed:0`), starved-via-403 (cycles with insufficient-funds errors), healthy (recent non-zero orders), indeterminate (empty/malformed). Real assertions.
- [ ] Step 2: `uv run pytest tests/unit/monitoring/test_trade_starvation.py -q` → fails.
- [ ] Step 3: Implement `trade_starvation.py` mirroring `feature_starvation.py`'s observe-only, fail-soft shape + `StarvationVerdict` dataclass.
- [ ] Step 4: Tests pass; `ruff`/`mypy` clean.
- [ ] Step 5: Wire `/api/portal/trade-starvation` (read-only) + add to `portal_openapi.yaml`; run the panes/OpenAPI-drift check.
- [ ] Step 6: Commit `feat(monitoring): trade-starvation tripwire (observe-only) — catches a silently-dry paper rail`.

---

## Follow-ups (documented, out of scope)
- **BP-aware CSP sizing** (the 28,490-on-a-micro-account oversizing) — the OCaml CSP strategy should size to `alpaca_client.ml:247`'s available `buying_power` (or skip). Task 2 already prevents the halt; sizing is an optimization.
- **Auto-recovery**: a periodic cancel-stale-orders / paper-BP-restore job so an operator `!` command isn't needed on recurrence.
- Alert routing: wire the tripwire verdict into the structured-webhook alerter (today it's portal-surfaced read-only).

## Self-review
- Kill switch preserved for real faults (Task 2 exempts ONLY narrow insufficient-funds; contrast-test asserts genuine faults still trip). ✅
- Tripwire observe-only, fail-soft, off the order path. ✅
- OCaml + Python are independent; either can land alone. ✅
