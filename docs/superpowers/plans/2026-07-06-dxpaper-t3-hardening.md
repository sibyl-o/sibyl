# dx-paper T3 — final hardening tier Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the last correctness/robustness gaps in the deployed Alpaca CSP-wheel engine: DRY the transport wrapper, guard against T2's abandoned-cycle stale writes, restore the kill-switch across restart, and refuse to trade blind on an unknown startup portfolio.

**Architecture:** Four independent OCaml/Async changes scoped to the deployed Alpaca path + the shared trader loop / transport lib. No 5-command abstraction (panel-rejected as YAGNI). No systemd unit change — deploy = binary rebuild + restart.

**Tech Stack:** OCaml, Jane Street `Core`+`Async`, cohttp-async. Tests: Alcotest under `ocaml/test/`, run `cd ocaml && eval $(opam env) && dune build && dune test`.

## Global Constraints

- Scoped to the DEPLOYED Alpaca path + shared trader/transport lib. No systemd unit change.
- #3 guards ONLY order placement (`execute_signal`) — NOT every write. `on_cycle`/`on_checkpoint` are not abandoned and get no guard.
- #4 adds NO `graceful_shutdown` change; document the "clean restart clears / crash preserves" semantic in code comments.
- New env flags default OFF (safe): `SIBYL_DX_RESET_KILLSWITCH` (#4 escape hatch), `SIBYL_DX_ALLOW_STARTUP_POSITIONS` (#5 override).
- Policy decisions unit-tested as PURE helpers (inject state; no live exchange).
- Preserve T1 (watchdog, `Monitor.try_with ~rest:\`Log`) + T2 (transport deadline/breaker/zombie guard/interruptible sleep) behavior exactly.
- Use Edit/Write, NOT sed. Full `dune test` stays green after every task (the regression guard).

---

### Task 1: Hoist the duplicated transport wrapper (#1, pure DRY)

**Files:**
- Create: `ocaml/lib/exchange/http_request.ml` (+ `.mli`)
- Modify: `ocaml/lib/exchange/alpaca_rest.ml`, `kalshi_rest.ml`, `polymarket_rest.ml`
- Test: `ocaml/test/test_http_request.ml`; Modify `ocaml/test/dune`

**Interfaces:**
- Produces (`http_request.mli`):
  ```
  open! Core
  open Async
  (* Guard a whole request through a breaker: one record per call. Reject fast
     (Error "<label>: <reason>") while open; else run [body], record success on
     Ok / failure on Error. *)
  val with_breaker :
    Circuit_breaker.t -> label:string -> now:(unit -> Time_ns.t)
    -> (unit -> ('a, string) Result.t Deferred.t)
    -> ('a, string) Result.t Deferred.t
  (* Bound one HTTP attempt: run [f] (a transport-specific cohttp-call + body
     read) under a deadline, catching a raised connection exn. Returns
     `Result of the value, or `Timeout. Never raises. *)
  val run_attempt_with_deadline :
    timeout_s:float
    -> (unit -> 'a Deferred.t)
    -> [ `Result of 'a | `Timeout | `Exn of exn ] Deferred.t
  ```

- [ ] **Step 1: Confirm the three `with_breaker` copies are identical modulo label.**

Run: `cd ocaml && for f in alpaca kalshi polymarket; do sed -n '/let with_breaker/,/for_testing_with_breaker/p' lib/exchange/${f}_rest.ml; echo "=== $f ==="; done`
Expected: the three bodies differ ONLY in the label string (`"alpaca:"`/`"kalshi:"`/`"polymarket:"`). If any differs otherwise, STOP and report — do not homogenize divergent behavior.

- [ ] **Step 2: Write the failing test** — `ocaml/test/test_http_request.ml`

```ocaml
open! Core
open Async

let run f = Thread_safe.block_on_async_exn f
let t0 = Time_ns.epoch

let test_open_breaker_fails_fast () =
  run (fun () ->
    let breaker = Sibyl_exchange.Circuit_breaker.create ~max_consecutive_failures:1 () in
    let calls = ref 0 in
    let body () = incr calls; return (Error "boom") in
    let%bind _ = Sibyl_exchange.Http_request.with_breaker breaker ~label:"x" ~now:(fun () -> t0) body in
    let%bind r2 = Sibyl_exchange.Http_request.with_breaker breaker ~label:"x" ~now:(fun () -> t0) body in
    Alcotest.(check int) "body called once" 1 !calls;
    Alcotest.(check bool) "2nd is circuit-open" true
      (match r2 with Error e -> String.is_substring e ~substring:"circuit open" | Ok _ -> false);
    return ())

let test_deadline_times_out () =
  run (fun () ->
    let%bind r = Sibyl_exchange.Http_request.run_attempt_with_deadline ~timeout_s:0.05
                   (fun () -> Deferred.never ()) in
    Alcotest.(check bool) "hang -> `Timeout" true (match r with `Timeout -> true | _ -> false);
    return ())

let test_deadline_passes_result () =
  run (fun () ->
    let%bind r = Sibyl_exchange.Http_request.run_attempt_with_deadline ~timeout_s:5.0
                   (fun () -> return 42) in
    Alcotest.(check bool) "fast -> `Result 42" true (match r with `Result 42 -> true | _ -> false);
    return ())

let test_deadline_catches_exn () =
  run (fun () ->
    let%bind r = Sibyl_exchange.Http_request.run_attempt_with_deadline ~timeout_s:5.0
                   (fun () -> failwith "conn refused") in
    Alcotest.(check bool) "raise -> `Exn" true (match r with `Exn _ -> true | _ -> false);
    return ())

let () =
  Alcotest.run "http_request"
    [ ("breaker", [ Alcotest.test_case "open_fails_fast" `Quick test_open_breaker_fails_fast ])
    ; ("deadline",
       [ Alcotest.test_case "times_out" `Quick test_deadline_times_out
       ; Alcotest.test_case "passes_result" `Quick test_deadline_passes_result
       ; Alcotest.test_case "catches_exn" `Quick test_deadline_catches_exn ]) ]
```

- [ ] **Step 3: Register `test_http_request` in `ocaml/test/dune` and confirm build FAILS** (`Unbound module Sibyl_exchange.Http_request`).

Run: `cd ocaml && eval $(opam env) && dune build test/test_http_request.exe 2>&1 | tail`

- [ ] **Step 4: Write `http_request.mli` + `http_request.ml`.** The `.mli` is above. The `.ml`:

```ocaml
open! Core
open Async

let with_breaker breaker ~label ~now (body : unit -> ('a, string) Result.t Deferred.t)
  : ('a, string) Result.t Deferred.t =
  match Circuit_breaker.before_request breaker ~now:(now ()) with
  | `Reject reason -> return (Error (sprintf "%s: %s" label reason))
  | `Allow ->
    let%bind r = body () in
    (match r with
     | Ok _ as ok -> Circuit_breaker.record_success breaker; return ok
     | Error _ as err -> Circuit_breaker.record_failure breaker ~now:(now ()); return err)

let run_attempt_with_deadline ~timeout_s (f : unit -> 'a Deferred.t)
  : [ `Result of 'a | `Timeout | `Exn of exn ] Deferred.t =
  match%bind Monitor.try_with ~run:`Now ~rest:`Log (fun () ->
    Clock.with_timeout (sec timeout_s) (f ()))
  with
  | Ok (`Result v) -> return (`Result v)
  | Ok `Timeout -> return `Timeout
  | Error exn -> return (`Exn exn)
```

- [ ] **Step 5: Run the module test, confirm PASS.**

Run: `cd ocaml && eval $(opam env) && dune exec test/test_http_request.exe 2>&1 | tail -3`
Expected: `Test Successful … 4 tests run.`

- [ ] **Step 6: Rewire the three transports to the shared helpers.** For EACH of `alpaca_rest.ml`, `kalshi_rest.ml`, `polymarket_rest.ml`:
  - Delete the file-local `with_breaker` + `for_testing_with_breaker` alias; replace calls to `with_breaker t.breaker ~now:Time_ns.now (fun () -> …)` with `Http_request.with_breaker t.breaker ~label:"<exchange>" ~now:Time_ns.now (fun () -> …)`.
  - Replace the per-attempt `Monitor.try_with ~run:\`Now ~rest:\`Log (Clock.with_timeout (sec t.http_timeout_s) (<cohttp-call + Body.to_string>))` with `Http_request.run_attempt_with_deadline ~timeout_s:t.http_timeout_s (fun () -> <cohttp-call + Body.to_string, returning (response, body_str)>)`. Then match `\`Result (response, body_str)` / `\`Timeout` / `\`Exn exn` — mapping `\`Exn`→ the connection-error `retry_or_give_up` branch and `\`Timeout`→ the timeout `retry_or_give_up` branch (same messages as today). Keep each transport's own method-arm/header/empty-body glue INSIDE the thunk.
  - The existing `test_alpaca_breaker_wiring.ml` references `Alpaca_rest.for_testing_with_breaker`; since `with_breaker` moves out, update that test to call `Sibyl_exchange.Http_request.with_breaker … ~label:"alpaca"` (it's testing the same logic, now in the shared module) OR delete it as redundant with `test_http_request.ml` (the shared test covers it). Prefer updating it to keep the alpaca-labelled assertion.

- [ ] **Step 7: Build + FULL test (regression guard).**

Run: `cd ocaml && eval $(opam env) && dune build 2>&1 | grep -viE "libffi|search path" | tail; dune test 2>&1 | tail -3`
Expected: build clean; `dune test` exit 0 — Alpaca/Kalshi/Polymarket REST suites + circuit_breaker + http_request all green.

- [ ] **Step 8: Stage** (`git -C <worktree> add` the changed + new files). Do NOT commit (controller commits).

---

### Task 2: Targeted generation guard (#3)

**Files:** Modify `ocaml/lib/trading/trader.ml` (state record, `create_state`, `run_with_strategy` loop, `run_strategy_cycle` execute site). Test: `ocaml/test/test_cycle_timeout.ml` (extend).

**Interfaces:**
- Produces: `mutable generation : int` on `state`; `run_strategy_cycle` gains `~cycle_generation:int`; order placement guarded by `state.generation = cycle_generation`.

- [ ] **Step 1: Read `run_strategy_cycle` and locate every `execute_signal` call.**

Run: `cd ocaml && grep -n "execute_signal\|let run_strategy_cycle\|state.generation\|Clock.with_timeout (sec timeout_s)" lib/trading/trader.ml`
Note each `execute_signal` site inside `run_strategy_cycle`'s body (the main signal-execution loop and any reconciliation/fix path).

- [ ] **Step 2: Write the failing test** — add to `ocaml/test/test_cycle_timeout.ml`. This is the trickiest test: force a cycle timeout, let the abandoned cycle attempt an order after the generation advanced, assert it's discarded. Use the file's `SlowPaper`/`slow_delay_s` + a signal-emitting strategy. If a clean "stale order discarded" assertion is hard to construct via the loop, test the guard predicate directly: after a timeout the loop must have advanced `state.generation`, so assert `state.generation` increments on a timed-out cycle AND that a helper `should_execute ~state ~cycle_generation` returns false once generation advanced.

```ocaml
let test_generation_advances_on_timeout () =
  run_async (fun () ->
    slow_delay_s := 2.0;  (* force timeout vs the 0.1s bound *)
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = SlowPaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let gen0 = state.generation in
    let n = ref 0 in
    let%bind () =
      SlowPaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01) ~cycle_timeout_s:0.1
        ~on_cycle:(fun _ -> incr n; if !n >= 3 then state.running <- false; return ())
        ()
    in
    slow_delay_s := 0.0;
    Alcotest.(check bool) "generation advanced on timed-out cycles" true
      (state.generation > gen0);
    return ())
```
(If the plan's implementer can construct a stronger end-to-end "stale order discarded" assertion with the paper exchange's order log, prefer it — but the generation-advance assertion above is the minimum non-vacuous guard. Also add: a NON-timeout run leaves `state.generation` unchanged.)

- [ ] **Step 3: Verify FAIL** (`Unbound … state.generation`).

Run: `cd ocaml && eval $(opam env) && dune build test/test_cycle_timeout.exe 2>&1 | tail`

- [ ] **Step 4: Implement.**
  - Add `mutable generation : int` to the `state` record (near `mutable consecutive_cycle_timeouts`); init `= 0` in `create_state`.
  - In `run_with_strategy`, BEFORE the cycle runs, capture `let cycle_generation = state.generation in`. On the `\`Timeout` branch of the cycle `Clock.with_timeout` (where `is_timeout` becomes true), also do `state.generation <- state.generation + 1`.
  - Thread `~cycle_generation` into the `run_strategy_cycle` call (add the labelled param to its signature, default not needed — it's internal; but if other callers exist (backtest engine, tests), give it `?(cycle_generation = 0)` optional OR add it required and update those callers — grep `run_strategy_cycle` callers first; the T2 review found `backtesting/engine.ml` + ~35 tests call it, so make it `?(cycle_generation = 0)` OPTIONAL to avoid churning every caller).
  - Guard each `execute_signal` site inside `run_strategy_cycle`:
    ```ocaml
    if state.generation = cycle_generation
    then (let%bind _result = execute_signal state sig_ in return ())
    else (Option.iter logger ~f:(fun l ->
            Dx_log.log_event l ~level:Warn ~event:"stale_cycle_order_discarded"
              ~fields:[ "cycle_generation", `Int cycle_generation
                      ; "current_generation", `Int state.generation ]);
          return ())
    ```
  - Do NOT guard non-order writes. Do NOT touch on_cycle/on_checkpoint.

- [ ] **Step 5: Run new test + full test.**

Run: `cd ocaml && eval $(opam env) && dune exec test/test_cycle_timeout.exe 2>&1 | tail -3 && dune test 2>&1 | tail -3`
Expected: new case(s) pass; full `dune test` exit 0.

- [ ] **Step 6: Stage.** Do NOT commit.

---

### Task 3: Restore kill-switch across restart (#4)

**Files:** Modify `ocaml/bin/main.ml` (`paper_alpaca_command` startup). Test: `ocaml/test/test_killswitch_restore.ml` (new) + `ocaml/test/dune`.

**Interfaces:**
- Consumes: `Checkpoint.load : path:string -> (Checkpoint.t option, string) Result.t` (grep exact sig), `Kill_switch.restore_state` (grep sig — used at `main.ml:1096` in paper_command), `Kill_switch.snapshot_state`.
- Produces: at Alpaca startup, a restored (sticky) kill-switch from the checkpoint unless `SIBYL_DX_RESET_KILLSWITCH=1`.

- [ ] **Step 1: Read the paper_command restore precedent + the Kill_switch restore/snapshot API.**

Run: `cd ocaml && sed -n '1085,1125p' bin/main.ml; grep -n "let restore_state\|let snapshot_state\|let killed\|let is_killed" lib/risk/kill_switch.ml; grep -n "let load\|kill_switch_state" lib/trading/checkpoint.ml`

- [ ] **Step 2: Write the failing test** — `ocaml/test/test_killswitch_restore.ml`. Test the restore decision as a pure unit (no live Alpaca): build a Kill_switch, trip it, snapshot → restore into a fresh switch → assert killed; and the reset-flag path.

```ocaml
open! Core

let test_restore_tripped () =
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  Sibyl_risk.Kill_switch.trip ks ~reason:"daily loss";
  let snap = Sibyl_risk.Kill_switch.snapshot_state ks in
  let fresh = Sibyl_risk.Kill_switch.create_simple () in
  Alcotest.(check bool) "fresh not killed" false (Sibyl_risk.Kill_switch.is_killed fresh);
  Sibyl_risk.Kill_switch.restore_state fresh snap;
  Alcotest.(check bool) "restored switch is killed" true (Sibyl_risk.Kill_switch.is_killed fresh)

let () =
  Alcotest.run "killswitch_restore"
    [ ("restore", [ Alcotest.test_case "restore_tripped" `Quick test_restore_tripped ]) ]
```
(Adjust to the actual `is_killed`/`killed` accessor + `snapshot_state`/`restore_state` signatures found in Step 1. If `create_simple` doesn't exist, use the constructor the other tests use.)

- [ ] **Step 3: Register in dune, verify FAIL/red as appropriate.**

Run: `cd ocaml && eval $(opam env) && dune build test/test_killswitch_restore.exe 2>&1 | tail`

- [ ] **Step 4: Implement in `main.ml`.** After `build_trading_context` in `paper_alpaca_command` (~`:1572`), before the banner, insert a restore hook mirroring `paper_command:1089-1097` but WITHOUT the reset:
```ocaml
(* Restore a persisted kill-switch trip (T3 #4). Semantics: a CLEAN shutdown
   writes kill_switch_state = None (graceful_shutdown omits it), so a clean
   `systemctl restart` starts FRESH; a CRASH/watchdog-kill leaves a per-cycle
   checkpoint whose kill_switch_state carries the trip, so the restart starts
   HALTED-BUT-ALIVE until the operator clears it (a clean restart, or the
   SIBYL_DX_RESET_KILLSWITCH=1 escape hatch). Unlike paper_command we do NOT
   reset — the deployed engine keeps a programmatic trip sticky. *)
(match Sys.getenv "SIBYL_DX_RESET_KILLSWITCH" with
 | Some ("1" | "true") ->
   Core.printf "  Kill-switch : reset (SIBYL_DX_RESET_KILLSWITCH set)\n"
 | _ ->
   (match Sibyl_trading.Checkpoint.load ~path:ctx.checkpoint_path with
    | Ok (Some ckpt) ->
      (match ckpt.kill_switch_state with
       | Some snap ->
         Sibyl_risk.Kill_switch.restore_state ctx.kill_switch snap;
         if Sibyl_risk.Kill_switch.is_killed ctx.kill_switch then
           Core.printf "  Kill-switch : RESTORED (tripped) from checkpoint — halted until cleared\n"
       | None -> ())
    | Ok None | Error _ -> ()));
```
(Match the exact `Checkpoint.load` signature + field name + `is_killed`/`restore_state` names from Step 1. If `Checkpoint.load` returns a different shape, adapt.)

- [ ] **Step 5: Run test + full build/test.**

Run: `cd ocaml && eval $(opam env) && dune exec test/test_killswitch_restore.exe 2>&1 | tail -3 && dune build 2>&1 | grep -viE "libffi|search path" | tail; dune test 2>&1 | tail -3`
Expected: test passes; build clean; `dune test` exit 0.

- [ ] **Step 6: Stage.** Do NOT commit.

---

### Task 4: Pre-flight startup position check (#5)

**Files:** Modify `ocaml/bin/main.ml` (`paper_alpaca_command`, after the startup `get_positions`). Test: `ocaml/test/test_preflight_positions.ml` (new) + `ocaml/test/dune`.

**Interfaces:**
- Produces: a pure `preflight_position_verdict` helper + a startup trip-and-halt when it says `\`Trip`.

- [ ] **Step 1: Write the failing test** — `ocaml/test/test_preflight_positions.ml`. Test the PURE policy helper (no Alpaca I/O):

```ocaml
open! Core

(* The helper lives in main.ml but is pure; to unit-test it, define it in a
   tiny shared spot OR replicate its 3-line logic here as the contract. The
   plan's implementer should place `preflight_position_verdict` where a test
   can reach it — e.g. a small `Sibyl_trading.Preflight` module — OR expose it
   from main via a `Preflight` lib module. Prefer a `lib/trading/preflight.ml`. *)
let verdict = Sibyl_trading.Preflight.position_verdict

let test_empty_ok () =
  Alcotest.(check bool) "empty -> Ok" true (match verdict ~n_positions:0 ~allow_override:false with `Ok -> true | _ -> false)
let test_nonempty_trips () =
  Alcotest.(check bool) "nonempty -> Trip" true (match verdict ~n_positions:2 ~allow_override:false with `Trip _ -> true | _ -> false)
let test_override_ok () =
  Alcotest.(check bool) "nonempty+override -> Ok" true (match verdict ~n_positions:2 ~allow_override:true with `Ok -> true | _ -> false)

let () =
  Alcotest.run "preflight_positions"
    [ ("verdict",
       [ Alcotest.test_case "empty_ok" `Quick test_empty_ok
       ; Alcotest.test_case "nonempty_trips" `Quick test_nonempty_trips
       ; Alcotest.test_case "override_ok" `Quick test_override_ok ]) ]
```

- [ ] **Step 2: Register in dune; verify FAIL** (`Unbound module Sibyl_trading.Preflight`).

- [ ] **Step 3: Create `ocaml/lib/trading/preflight.ml` (+ `.mli`)** with the pure helper:
```ocaml
(* preflight.ml *)
open! Core
let position_verdict ~n_positions ~allow_override : [ `Ok | `Trip of string ] =
  if n_positions <= 0 || allow_override then `Ok
  else `Trip (sprintf "pre-flight: %d unaccounted startup positions" n_positions)
```
```
(* preflight.mli *)
open! Core
(** Startup consistency verdict for the flatten-on-shutdown CSP wheel: a
    non-empty position set at startup is unaccounted (the wheel ignores
    exchange positions), unless overridden. *)
val position_verdict : n_positions:int -> allow_override:bool -> [ `Ok | `Trip of string ]
```
Add `preflight` to `lib/trading/dune`'s modules if it uses an explicit `(modules …)` list (check; most dune libs auto-include).

- [ ] **Step 4: Wire it into `main.ml`.** After the startup `get_positions` (~`:1566`, where `positions` is bound), before/around `build_trading_context`, apply the verdict against `ctx.kill_switch` (note: this must run AFTER the kill-switch exists — i.e. after `build_trading_context` builds `ctx.kill_switch`, OR trip a flag and apply post-context). Simplest ordering: after `build_trading_context`, compute the verdict and trip:
```ocaml
(* Pre-flight (T3 #5): the CSP wheel ignores exchange positions and flattens on
   shutdown, so a non-empty startup portfolio is unaccounted — trip the switch
   (halted-but-alive: observable, no crash-loop) rather than trade blind.
   Override with SIBYL_DX_ALLOW_STARTUP_POSITIONS=1. A failed startup fetch
   (positions = []) fails open: the T2-hardened transport already retried, and a
   down venue can't trade (breaker). *)
let allow_startup_positions =
  match Sys.getenv "SIBYL_DX_ALLOW_STARTUP_POSITIONS" with Some ("1"|"true") -> true | _ -> false in
(match Sibyl_trading.Preflight.position_verdict
         ~n_positions:(List.length positions) ~allow_override:allow_startup_positions with
 | `Ok -> ()
 | `Trip reason ->
   Sibyl_risk.Kill_switch.trip ctx.kill_switch ~reason;
   Core.printf "  Pre-flight  : HALTED — %s (set SIBYL_DX_ALLOW_STARTUP_POSITIONS=1 to override)\n" reason);
```
Place this AFTER the #4 restore hook (both after `build_trading_context`). Ordering note: if #4 already restored a trip, #5 tripping again is harmless (already killed).

- [ ] **Step 5: Run test + full build/test.**

Run: `cd ocaml && eval $(opam env) && dune exec test/test_preflight_positions.exe 2>&1 | tail -3 && dune build 2>&1 | grep -viE "libffi|search path" | tail; dune test 2>&1 | tail -3`
Expected: 3/3 pass; build clean; `dune test` exit 0.

- [ ] **Step 6: Stage.** Do NOT commit.

---

## Final verification (after all tasks)

```bash
cd ocaml && eval $(opam env) && dune build && dune test        # all green, exit 0
cd .. && env -u VIRTUAL_ENV just pre-push                       # exit 0 (OCaml build+test + guards)
```

## Deploy (after merge)

Pure binary change. gmk: `git pull` → `cd ocaml && eval $(opam env) && dune build` → `systemctl --user restart sibyl-dx-paper`. Verify healthy cycles. New env flags (`SIBYL_DX_RESET_KILLSWITCH`, `SIBYL_DX_ALLOW_STARTUP_POSITIONS`) default OFF.
