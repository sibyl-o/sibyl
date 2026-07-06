# dx-paper T2 — I/O supervision + prompt shutdown Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make every dx-paper exchange HTTP call time-bounded and fail-fast, self-restart a live-but-wedged engine, and make shutdown prompt.

**Architecture:** Two new pure modules (`Circuit_breaker`, `Http_deadline`) are unit-tested in isolation, then wired as thin wrappers around the existing `alpaca_rest.ml::request_with_retry` — the deadline per HTTP *attempt*, the breaker per *request* — without disturbing its existing 429/5xx retry/backoff semantics. Two small edits to the `trader.ml` cycle loop add a consecutive-timeout self-restart (zombie guard) and an interruptible inter-cycle sleep (prompt shutdown). All OCaml/Async; no systemd unit change.

**Tech Stack:** OCaml, Jane Street `Core` + `Async` (`Clock.with_timeout`, `sec`, `Ivar`, `Deferred.choose`, `Time_ns`), `cohttp-async`. Tests: Alcotest under `ocaml/test/`, run via `cd ocaml && eval $(opam env) && dune test`.

## Global Constraints

- No change to the `EXCHANGE` module type (`ocaml/lib/exchange/exchange_intf.ml`) — deadlines are transport-internal, not new signature params.
- No systemd unit change — the unit is already `Type=notify`/`WatchdogSec=300` from T1. Deploy = `dune build` + `systemctl --user restart sibyl-dx-paper`. No sudo, no unit swap.
- Defaults (must not false-trip the deployed csp config — interval 60s, cycle_timeout 60s default): **http deadline 10.0s**, **breaker 3 consecutive failures / 30.0s cooldown**, **zombie guard 5 consecutive cycle timeouts**.
- The zombie guard counts `is_timeout` cycles ONLY — never `KILLED`/error cycles — so it can never fire on an intentional kill-switch halt.
- Tests must not couple to wall-clock: inject a `~now : unit -> Time_ns.t` thunk for breaker cooldown; use tiny real timeouts (≤0.1s) against `Deferred.never ()` for the deadline; inject an `~on_zombie` hook instead of calling `Core.exit` in the zombie test.
- Preserve all T1 loop structure: do NOT remove the `WATCHDOG=1` ping, the `Monitor.try_with ~rest:\`Log`, or the `Clock.with_timeout` cycle bound.
- Follow existing test conventions: `open! Core`, `open Async` where needed, `run_async`/`Thread_safe.block_on_async_exn` harness as in `ocaml/test/test_cycle_timeout.ml`.

---

### Task 1: `Circuit_breaker` module

**Files:**
- Create: `ocaml/lib/exchange/circuit_breaker.ml`
- Create: `ocaml/lib/exchange/circuit_breaker.mli`
- Test: `ocaml/test/test_circuit_breaker.ml`
- Modify: `ocaml/test/dune` (add `test_circuit_breaker` to the `(tests (names …))` stanza — see existing entries like `test_sd_notify`)

**Interfaces:**
- Produces:
  ```
  type t
  val create : ?max_consecutive_failures:int -> ?cooldown_s:float -> unit -> t
  val before_request : t -> now:Core.Time_ns.t -> [ `Allow | `Reject of string ]
  val record_success : t -> unit
  val record_failure : t -> now:Core.Time_ns.t -> unit
  val state : t -> [ `Closed | `Open | `Half_open ]
  ```
  Defaults: `max_consecutive_failures = 3`, `cooldown_s = 30.0`. Pure/synchronous (no Async). Designed for sequential callers (the cycle engine makes one request at a time).

- [ ] **Step 1: Write the failing test** — `ocaml/test/test_circuit_breaker.ml`

```ocaml
open! Core

let t0 = Time_ns.epoch
let after_s s = Time_ns.add t0 (Time_ns.Span.of_sec s)

let test_trips_after_threshold () =
  let cb = Sibyl_exchange.Circuit_breaker.create ~max_consecutive_failures:3 ~cooldown_s:30.0 () in
  let open Sibyl_exchange.Circuit_breaker in
  Alcotest.(check bool) "starts closed" true (Poly.equal (state cb) `Closed);
  record_failure cb ~now:t0;
  record_failure cb ~now:t0;
  Alcotest.(check bool) "still closed at 2" true (Poly.equal (state cb) `Closed);
  record_failure cb ~now:t0;
  Alcotest.(check bool) "open at 3" true (Poly.equal (state cb) `Open);
  Alcotest.(check bool) "rejects while open" true
    (match before_request cb ~now:(after_s 1.0) with `Reject _ -> true | `Allow -> false)

let test_success_resets () =
  let open Sibyl_exchange.Circuit_breaker in
  let cb = create ~max_consecutive_failures:3 () in
  record_failure cb ~now:t0; record_failure cb ~now:t0;
  record_success cb;
  record_failure cb ~now:t0; record_failure cb ~now:t0;
  Alcotest.(check bool) "counter reset by success" true (Poly.equal (state cb) `Closed)

let test_half_open_after_cooldown () =
  let open Sibyl_exchange.Circuit_breaker in
  let cb = create ~max_consecutive_failures:1 ~cooldown_s:30.0 () in
  record_failure cb ~now:t0;                       (* -> Open at t0 *)
  Alcotest.(check bool) "reject before cooldown" true
    (match before_request cb ~now:(after_s 10.0) with `Reject _ -> true | `Allow -> false);
  Alcotest.(check bool) "half-open allows after cooldown" true
    (match before_request cb ~now:(after_s 31.0) with `Allow -> true | `Reject _ -> false);
  Alcotest.(check bool) "state is half_open" true (Poly.equal (state cb) `Half_open);
  record_success cb;
  Alcotest.(check bool) "probe success closes" true (Poly.equal (state cb) `Closed)

let test_half_open_probe_failure_reopens () =
  let open Sibyl_exchange.Circuit_breaker in
  let cb = create ~max_consecutive_failures:1 ~cooldown_s:30.0 () in
  record_failure cb ~now:t0;
  ignore (before_request cb ~now:(after_s 31.0) : [ `Allow | `Reject of string ]);
  record_failure cb ~now:(after_s 31.0);
  Alcotest.(check bool) "probe failure reopens" true (Poly.equal (state cb) `Open)

let () =
  Alcotest.run "circuit_breaker"
    [ ( "breaker"
      , [ Alcotest.test_case "trips_after_threshold" `Quick test_trips_after_threshold
        ; Alcotest.test_case "success_resets" `Quick test_success_resets
        ; Alcotest.test_case "half_open_after_cooldown" `Quick test_half_open_after_cooldown
        ; Alcotest.test_case "half_open_probe_failure_reopens" `Quick test_half_open_probe_failure_reopens
        ] ) ]
```

- [ ] **Step 2: Add `test_circuit_breaker` to `ocaml/test/dune`** (in the `(names …)` list, alphabetically near the others). Then run to verify it FAILS to build:

Run: `cd ocaml && eval $(opam env) && dune build test/test_circuit_breaker.exe 2>&1 | tail`
Expected: build error — `Unbound module Sibyl_exchange.Circuit_breaker`.

- [ ] **Step 3: Write `ocaml/lib/exchange/circuit_breaker.mli`**

```ocaml
(** Per-connection circuit breaker for exchange HTTP: trips after N consecutive
    request failures, fails fast while open, allows one probe after a cooldown.
    Synchronous/pure; caller supplies [now] so cooldown is testable. Designed
    for sequential use (the cycle engine issues one request at a time). *)
open! Core

type t

val create : ?max_consecutive_failures:int -> ?cooldown_s:float -> unit -> t

(** [`Allow] to proceed (transitions Open->Half_open once the cooldown elapsed),
    or [`Reject reason] to fail fast without a network call. *)
val before_request : t -> now:Time_ns.t -> [ `Allow | `Reject of string ]

val record_success : t -> unit
val record_failure : t -> now:Time_ns.t -> unit
val state : t -> [ `Closed | `Open | `Half_open ]
```

- [ ] **Step 4: Write `ocaml/lib/exchange/circuit_breaker.ml`**

```ocaml
open! Core

type st = Closed | Open | Half_open

type t =
  { mutable st : st
  ; mutable consecutive_failures : int
  ; mutable opened_at : Time_ns.t
  ; max_consecutive_failures : int
  ; cooldown : Time_ns.Span.t
  }

let create ?(max_consecutive_failures = 3) ?(cooldown_s = 30.0) () =
  { st = Closed
  ; consecutive_failures = 0
  ; opened_at = Time_ns.epoch
  ; max_consecutive_failures
  ; cooldown = Time_ns.Span.of_sec cooldown_s
  }

let before_request t ~now =
  match t.st with
  | Closed | Half_open -> `Allow
  | Open ->
    if Time_ns.( >= ) now (Time_ns.add t.opened_at t.cooldown)
    then ( t.st <- Half_open; `Allow )
    else `Reject "circuit open"

let record_success t =
  t.st <- Closed;
  t.consecutive_failures <- 0

let record_failure t ~now =
  t.consecutive_failures <- t.consecutive_failures + 1;
  match t.st with
  | Half_open -> t.st <- Open; t.opened_at <- now
  | Open -> t.opened_at <- now
  | Closed ->
    if t.consecutive_failures >= t.max_consecutive_failures
    then ( t.st <- Open; t.opened_at <- now )

let state t = match t.st with
  | Closed -> `Closed | Open -> `Open | Half_open -> `Half_open
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `cd ocaml && eval $(opam env) && dune exec test/test_circuit_breaker.exe 2>&1 | tail -3`
Expected: `Test Successful … 4 tests run.`

- [ ] **Step 6: Commit**

```bash
git add ocaml/lib/exchange/circuit_breaker.ml ocaml/lib/exchange/circuit_breaker.mli ocaml/test/test_circuit_breaker.ml ocaml/test/dune
git commit -m "feat(ocaml): circuit breaker for exchange HTTP transport"
```

---

### Task 2: `Http_deadline` helper + wire per-attempt deadline into Alpaca transport

**Files:**
- Create: `ocaml/lib/exchange/http_deadline.ml`
- Create: `ocaml/lib/exchange/http_deadline.mli`
- Modify: `ocaml/lib/exchange/alpaca_rest.ml` (the `request_with_retry` cohttp call site, ~lines 42–89 — read the file first)
- Test: `ocaml/test/test_http_deadline.ml`
- Modify: `ocaml/test/dune`

**Interfaces:**
- Consumes: nothing.
- Produces:
  ```
  val default_http_timeout_s : float   (* = 10.0 *)
  (* Runs [f ()] under a [timeout_s] deadline. On timeout returns
     Error "<label>: request timed out after <n>s" and the in-flight
     deferred is abandoned (see note). *)
  val with_deadline :
    ?label:string -> timeout_s:float
    -> (unit -> ('a, string) Core.Result.t Async.Deferred.t)
    -> ('a, string) Core.Result.t Async.Deferred.t
  ```

- [ ] **Step 1: Write the failing test** — `ocaml/test/test_http_deadline.ml`

```ocaml
open! Core
open Async

let run f = Thread_safe.block_on_async_exn f

let test_times_out_on_hang () =
  run (fun () ->
    let%bind r =
      Sibyl_exchange.Http_deadline.with_deadline ~label:"test" ~timeout_s:0.05
        (fun () -> Deferred.never ())
    in
    Alcotest.(check bool) "hang -> Error timed out" true
      (match r with Error e -> String.is_substring e ~substring:"timed out" | Ok () -> false);
    return ())

let test_passes_ok_through () =
  run (fun () ->
    let%bind r =
      Sibyl_exchange.Http_deadline.with_deadline ~timeout_s:5.0 (fun () -> return (Ok 42))
    in
    Alcotest.(check bool) "fast Ok passes" true (match r with Ok 42 -> true | _ -> false);
    return ())

let test_passes_error_through () =
  run (fun () ->
    let%bind r =
      Sibyl_exchange.Http_deadline.with_deadline ~timeout_s:5.0
        (fun () -> return (Error "boom"))
    in
    Alcotest.(check bool) "fast Error passes verbatim" true
      (match r with Error "boom" -> true | _ -> false);
    return ())

let () =
  Alcotest.run "http_deadline"
    [ ( "deadline"
      , [ Alcotest.test_case "times_out_on_hang" `Quick test_times_out_on_hang
        ; Alcotest.test_case "passes_ok_through" `Quick test_passes_ok_through
        ; Alcotest.test_case "passes_error_through" `Quick test_passes_error_through
        ] ) ]
```

- [ ] **Step 2: Add `test_http_deadline` to `ocaml/test/dune`, verify FAIL**

Run: `cd ocaml && eval $(opam env) && dune build test/test_http_deadline.exe 2>&1 | tail`
Expected: `Unbound module Sibyl_exchange.Http_deadline`.

- [ ] **Step 3: Write `ocaml/lib/exchange/http_deadline.mli`**

```ocaml
(** Bound a single async request by a wall-clock deadline. On timeout the
    in-flight deferred is abandoned (Async cannot force-cancel it, but the
    caller stops waiting) and an Error is returned. Used per HTTP *attempt*
    inside the transport's retry loop. *)
open! Core
open Async

val default_http_timeout_s : float

val with_deadline :
  ?label:string
  -> timeout_s:float
  -> (unit -> ('a, string) Result.t Deferred.t)
  -> ('a, string) Result.t Deferred.t
```

- [ ] **Step 4: Write `ocaml/lib/exchange/http_deadline.ml`**

```ocaml
open! Core
open Async

let default_http_timeout_s = 10.0

let with_deadline ?(label = "http") ~timeout_s f =
  match%bind Clock.with_timeout (sec timeout_s) (f ()) with
  | `Result r -> return r
  | `Timeout ->
    return (Error (sprintf "%s: request timed out after %.1fs" label timeout_s))
```

- [ ] **Step 5: Run the helper tests, verify PASS**

Run: `cd ocaml && eval $(opam env) && dune exec test/test_http_deadline.exe 2>&1 | tail -3`
Expected: `Test Successful … 3 tests run.`

- [ ] **Step 6: Wire the deadline into `alpaca_rest.ml`.** Read `ocaml/lib/exchange/alpaca_rest.ml` around `request_with_retry` (~36–89). The cohttp call currently looks like:
```ocaml
let%bind response, resp_body =
  match meth, body_cohttp with
  | `GET, _       -> Cohttp_async.Client.get    ~headers uri
  | `POST, Some b -> Cohttp_async.Client.post   ~headers ~body:b uri
  ...
in
```
Wrap ONLY this cohttp call in a per-attempt deadline, routing a timeout into the SAME retryable path the code already uses for a transport/connection failure. Concretely, add a `?http_timeout_s` field to the client `t` (default `Http_deadline.default_http_timeout_s`; thread it through the `t` constructor — grep the `type t` and its `create`/builder in this file), then:
```ocaml
match%bind
  Clock.with_timeout (sec t.http_timeout_s)
    (match meth, body_cohttp with
     | `GET, _       -> Cohttp_async.Client.get    ~headers uri
     | `POST, Some b -> Cohttp_async.Client.post   ~headers ~body:b uri
     | `POST, None   -> Cohttp_async.Client.post   ~headers uri
     | `DELETE, _    -> Cohttp_async.Client.delete ~headers uri
     | _ -> failwith "unsupported method")
with
| `Result (response, resp_body) -> (* existing status/retry handling, unchanged *)
| `Timeout ->
  (* treat exactly like the existing retryable transport error: log + retry
     up to max_retries, else return Error "... timed out after Ns". Match the
     shape of the current 429/5xx retry branch you see in this function. *)
```
If `request_with_retry` does NOT already catch cohttp connection exceptions, ALSO wrap the whole attempt in `Monitor.try_with ~run:\`Now (fun () -> …)` so a raised connection error becomes a retryable `Error` rather than escaping — but only if the current code doesn't already handle it (check first; do not double-wrap).

- [ ] **Step 7: Build + full test to confirm no regression**

Run: `cd ocaml && eval $(opam env) && dune build 2>&1 | grep -viE "libffi|search path" | tail; dune test 2>&1 | tail -3`
Expected: build clean, `dune test` exit 0 (existing alpaca tests still pass).

- [ ] **Step 8: Commit**

```bash
git add ocaml/lib/exchange/http_deadline.ml ocaml/lib/exchange/http_deadline.mli ocaml/lib/exchange/alpaca_rest.ml ocaml/test/test_http_deadline.ml ocaml/test/dune
git commit -m "feat(ocaml): per-attempt HTTP deadline; bound Alpaca transport requests"
```

---

### Task 3: Wire the circuit breaker into the Alpaca transport (per-request)

**Files:**
- Modify: `ocaml/lib/exchange/alpaca_rest.ml` (the `t` record + `request_with_retry` entry/exit)
- Test: `ocaml/test/test_alpaca_breaker_wiring.ml` (a focused seam test — see Step 1)
- Modify: `ocaml/test/dune`

**Interfaces:**
- Consumes: `Circuit_breaker` (Task 1). `Time_ns.now` for the production `now`.
- Produces: a `Circuit_breaker.t` living in the rest client `t`; `request_with_retry` fails fast when the breaker is open and records success/failure per request.

**Design:** the breaker guards the WHOLE request (one record per `request_with_retry` call), whereas the deadline (Task 2) is per attempt. To make the wiring testable without a network, extract the breaker glue into a tiny higher-order function in this file:
```ocaml
let with_breaker breaker ~now (body : unit -> ('a, string) Result.t Deferred.t)
  : ('a, string) Result.t Deferred.t =
  match Circuit_breaker.before_request breaker ~now:(now ()) with
  | `Reject reason -> return (Error (sprintf "alpaca: %s" reason))
  | `Allow ->
    let%bind r = body () in
    (match r with
     | Ok _ as ok -> Circuit_breaker.record_success breaker; return ok
     | Error _ as err -> Circuit_breaker.record_failure breaker ~now:(now ()); return err)
```
Expose `with_breaker` (add to the `.mli` if the file has one, else it is module-local — the test then targets a thin wrapper you expose for testing, e.g. `for_testing_with_breaker`). `request_with_retry` becomes `with_breaker t.breaker ~now:Time_ns.now (fun () -> <existing retry body>)`.

- [ ] **Step 1: Write the failing test** — `ocaml/test/test_alpaca_breaker_wiring.ml`. Test the exposed `with_breaker` (or `for_testing_with_breaker`) against an injected body — NO network:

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
    (* first call: allowed, records failure -> trips (threshold 1) *)
    let%bind _ = Sibyl_exchange.Alpaca_rest.for_testing_with_breaker breaker ~now:(fun () -> t0) body in
    (* second call: breaker open -> must NOT invoke body *)
    let%bind r2 = Sibyl_exchange.Alpaca_rest.for_testing_with_breaker breaker ~now:(fun () -> t0) body in
    Alcotest.(check int) "body called once (2nd fast-failed)" 1 !calls;
    Alcotest.(check bool) "2nd returns circuit-open error" true
      (match r2 with Error e -> String.is_substring e ~substring:"circuit open" | Ok _ -> false);
    return ())

let test_success_passes_and_resets () =
  run (fun () ->
    let breaker = Sibyl_exchange.Circuit_breaker.create ~max_consecutive_failures:2 () in
    let body () = return (Ok 7) in
    let%bind r = Sibyl_exchange.Alpaca_rest.for_testing_with_breaker breaker ~now:(fun () -> t0) body in
    Alcotest.(check bool) "ok passes through" true (match r with Ok 7 -> true | _ -> false);
    return ())

let () =
  Alcotest.run "alpaca_breaker_wiring"
    [ ("wiring",
       [ Alcotest.test_case "open_breaker_fails_fast" `Quick test_open_breaker_fails_fast
       ; Alcotest.test_case "success_passes_and_resets" `Quick test_success_passes_and_resets ]) ]
```

- [ ] **Step 2: Add to dune, verify FAIL** — `Unbound value Sibyl_exchange.Alpaca_rest.for_testing_with_breaker`.

Run: `cd ocaml && eval $(opam env) && dune build test/test_alpaca_breaker_wiring.exe 2>&1 | tail`

- [ ] **Step 3: Implement.** In `alpaca_rest.ml`: add `breaker : Circuit_breaker.t` to the `t` record and construct it in the client builder (`Circuit_breaker.create ()` — defaults 3/30s). Add the `with_breaker` function above. Expose it under a testing alias: `let for_testing_with_breaker = with_breaker` (and add to `.mli` if present, or add a `.mli`-less export note). Wrap the existing `request_with_retry` body:
```ocaml
let request_with_retry t ... =
  with_breaker t.breaker ~now:Time_ns.now (fun () ->
    (* the entire existing retry/backoff/cohttp body, now returning the
       final ('a,string) Result.t Deferred.t *) )
```

- [ ] **Step 4: Run the wiring test + full test**

Run: `cd ocaml && eval $(opam env) && dune exec test/test_alpaca_breaker_wiring.exe 2>&1 | tail -3 && dune test 2>&1 | tail -3`
Expected: wiring test 2/2 pass; full `dune test` exit 0.

- [ ] **Step 5: Commit**

```bash
git add ocaml/lib/exchange/alpaca_rest.ml ocaml/test/test_alpaca_breaker_wiring.ml ocaml/test/dune
git commit -m "feat(ocaml): circuit-break the Alpaca transport per request"
```

---

### Task 4: Interruptible inter-cycle sleep (prompt shutdown)

**Files:**
- Modify: `ocaml/lib/trading/trader.ml` (the `state` record + `create_state` + `run_with_strategy` loop tail ~1189; add `request_shutdown`)
- Modify: `ocaml/bin/main.ml` (paper_alpaca signal handler ~1593–1600)
- Test: `ocaml/test/test_cycle_timeout.ml` (extend — reuse its harness/fixtures)

**Interfaces:**
- Produces: `mutable shutdown_requested : unit Ivar.t` on `state`; `val request_shutdown : state -> unit` (sets `running <- false` and fills the Ivar). Loop races `after interval` against `Ivar.read state.shutdown_requested`.

- [ ] **Step 1: Write the failing test** — add to `ocaml/test/test_cycle_timeout.ml` (uses the file's existing `run_async`, `make_ob`, `btc_perp`, `make_strategy`, `PaperTrader` helpers):

```ocaml
let test_request_shutdown_interrupts_sleep () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    (* long interval; request shutdown right after cycle 1 so the sleep is cut short *)
    let loop =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 30.0)
        ~on_cycle:(fun _ -> PaperTrader.request_shutdown state; return ())
        ()
    in
    (* if the sleep were NOT interruptible this would take ~30s; bound it well under *)
    match%bind Clock.with_timeout (sec 5.0) loop with
    | `Result () ->
      Alcotest.(check bool) "loop exited promptly on request_shutdown" true (not state.running);
      return ()
    | `Timeout -> Alcotest.fail "run_with_strategy did not honor request_shutdown within 5s")
```

- [ ] **Step 2: Verify FAIL** (`Unbound value PaperTrader.request_shutdown`).

Run: `cd ocaml && eval $(opam env) && dune build test/test_cycle_timeout.exe 2>&1 | tail`

- [ ] **Step 3: Implement in `trader.ml`.** Add to the `state` record (near `mutable running : bool`): `mutable shutdown_requested : unit Ivar.t`. In `create_state`, initialize `shutdown_requested = Ivar.create ()`. Add:
```ocaml
let request_shutdown state =
  state.running <- false;
  Ivar.fill_if_empty state.shutdown_requested ()
```
(If this Async version lacks `Ivar.fill_if_empty`, use `if Ivar.is_empty state.shutdown_requested then Ivar.fill state.shutdown_requested ()`. The build step below catches it either way.)
In `run_with_strategy`, replace the loop-tail `let%bind () = after interval in` (~1189) with:
```ocaml
let%bind () =
  Deferred.choose
    [ Deferred.choice (after interval) (fun () -> ())
    ; Deferred.choice (Ivar.read state.shutdown_requested) (fun () -> ()) ]
in
```

- [ ] **Step 4: Wire the signal handler in `main.ml`.** In `paper_alpaca_command`'s handler (~1593–1600) replace `trader_state.running <- false` with `Sibyl_trading.Trader.PaperTrader.request_shutdown trader_state` (use the exact module path the file uses for `trader_state`; grep how `trader_state` is typed/constructed — it is a `Make(Alpaca_client)` state, so call that functor instance's `request_shutdown`).

- [ ] **Step 5: Run the new test + full test**

Run: `cd ocaml && eval $(opam env) && dune exec test/test_cycle_timeout.exe 2>&1 | tail -3 && dune test 2>&1 | tail -3`
Expected: new case passes (loop exits < 5s); full `dune test` exit 0.

- [ ] **Step 6: Commit**

```bash
git add ocaml/lib/trading/trader.ml ocaml/bin/main.ml ocaml/test/test_cycle_timeout.ml
git commit -m "feat(ocaml): interruptible inter-cycle sleep for prompt shutdown"
```

---

### Task 5: Zombie guard (consecutive-timeout self-restart)

**Files:**
- Modify: `ocaml/lib/trading/trader.ml` (`state` + `run_with_strategy` loop; new `?on_zombie` + `?max_consecutive_cycle_timeouts` params)
- Test: `ocaml/test/test_cycle_timeout.ml` (extend)

**Interfaces:**
- Consumes: the `is_timeout` boolean already computed in the loop (T1).
- Produces: `run_with_strategy` gains `?on_zombie:(unit -> unit)` (default `fun () -> Core.exit 1`) and `?max_consecutive_cycle_timeouts:int` (default 5); `mutable consecutive_cycle_timeouts : int` on `state`.

- [ ] **Step 1: Write the failing test** — add to `ocaml/test/test_cycle_timeout.ml`. Use the file's existing mechanism for forcing a cycle timeout (grep the existing `test_timeout_*` cases to see how they inject a slow/hanging cycle + a small `~cycle_timeout_s`). Drive repeated timeouts and assert the injected `~on_zombie` fires at the threshold:

```ocaml
let test_zombie_guard_exits_after_consecutive_timeouts () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    (* a strategy whose cycle always exceeds the tiny cycle timeout — reuse the
       same slow-strategy helper the existing timeout tests use; if none exists,
       create one that sleeps longer than cycle_timeout_s. *)
    let strategy = make_slow_strategy ~sleep_s:0.2 () in
    let zombie_fired = ref false in
    let%bind () =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01) ~cycle_timeout_s:0.05
        ~max_consecutive_cycle_timeouts:3
        ~on_zombie:(fun () -> zombie_fired := true; state.running <- false)
        ()
    in
    Alcotest.(check bool) "zombie guard fired after 3 consecutive timeouts" true !zombie_fired;
    Alcotest.(check bool) "counter reached threshold" true (state.consecutive_cycle_timeouts >= 3);
    return ())
```
(If a `make_slow_strategy` helper does not exist, add one in the test file modeled on `make_strategy` but whose signal generation does `let%bind () = after (sec sleep_s) in …`.)

- [ ] **Step 2: Verify FAIL** (`Unbound … max_consecutive_cycle_timeouts` / `on_zombie` / `consecutive_cycle_timeouts`).

Run: `cd ocaml && eval $(opam env) && dune build test/test_cycle_timeout.exe 2>&1 | tail`

- [ ] **Step 3: Implement in `trader.ml`.** Add `mutable consecutive_cycle_timeouts : int` to `state` (init 0 in `create_state`). Add `?(on_zombie = fun () -> Core.exit 1)` and `?(max_consecutive_cycle_timeouts = 5)` params to `run_with_strategy`. In the loop, AFTER `is_timeout` is known and AFTER the `WATCHDOG=1` ping, BEFORE the interval sleep:
```ocaml
if is_timeout
then begin
  state.consecutive_cycle_timeouts <- state.consecutive_cycle_timeouts + 1;
  if state.consecutive_cycle_timeouts >= max_consecutive_cycle_timeouts then begin
    Option.iter logger ~f:(fun l ->
      Dx_log.log_event l ~level:Error_ ~event:"zombie_exit"
        ~fields:[ "consecutive_cycle_timeouts", `Int state.consecutive_cycle_timeouts ]);
    Out_channel.flush Out_channel.stdout;
    on_zombie ()
  end
end
else state.consecutive_cycle_timeouts <- 0;
```
Place this so a non-timeout cycle resets the counter (the `else` branch). Do NOT count `KILLED`/error cycles — only `is_timeout`.

- [ ] **Step 4: Run new test + full test**

Run: `cd ocaml && eval $(opam env) && dune exec test/test_cycle_timeout.exe 2>&1 | tail -3 && dune test 2>&1 | tail -3`
Expected: new case passes; full `dune test` exit 0.

- [ ] **Step 5: Commit**

```bash
git add ocaml/lib/trading/trader.ml ocaml/test/test_cycle_timeout.ml
git commit -m "feat(ocaml): zombie guard — self-restart after N consecutive cycle timeouts"
```

---

### Task 6: Apply deadline + breaker to Kalshi & Polymarket transports (uniformity)

**Files:**
- Modify: `ocaml/lib/exchange/kalshi_rest.ml`, `ocaml/lib/exchange/polymarket_rest.ml`
- Test: rely on the shared `Http_deadline`/`Circuit_breaker` unit tests (Tasks 1–2) + full-suite regression; no new per-transport test unless a transport diverges structurally.

**Interfaces:**
- Consumes: `Http_deadline.with_deadline` (Task 2), `Circuit_breaker` (Task 1), the `with_breaker` pattern (Task 3).

- [ ] **Step 1: Read both files' `request_with_retry` (or equivalent).** Confirm they mirror `alpaca_rest.ml` (the HTTP-layer investigation said they are structurally identical cohttp-async transports).

- [ ] **Step 2: Apply the same two edits to each** — a per-attempt `Clock.with_timeout (sec t.http_timeout_s)` around the cohttp call (add the `http_timeout_s` field defaulting to `Http_deadline.default_http_timeout_s`), and a `with_breaker t.breaker ~now:Time_ns.now (fun () -> …)` around the request body (add a `breaker` field). Mirror Task 2 Step 6 and Task 3 Step 3 exactly, substituting the label ("kalshi" / "polymarket").

- [ ] **Step 3: Build + full test**

Run: `cd ocaml && eval $(opam env) && dune build 2>&1 | grep -viE "libffi|search path" | tail; dune test 2>&1 | tail -3`
Expected: build clean, `dune test` exit 0.

- [ ] **Step 4: Commit**

```bash
git add ocaml/lib/exchange/kalshi_rest.ml ocaml/lib/exchange/polymarket_rest.ml
git commit -m "feat(ocaml): bound + circuit-break Kalshi and Polymarket transports"
```

---

## Final verification (after all tasks)

```bash
cd ocaml && eval $(opam env) && dune build && dune test    # all green, exit 0
cd .. && env -u VIRTUAL_ENV just pre-push                  # exit 0 (OCaml build+test + guards)
```

## Deploy (after merge)

Pure binary change (no unit/tmpfiles/sudo). On gmk: `git pull` main → `cd ocaml && eval $(opam env) && dune build` → `systemctl --user restart sibyl-dx-paper`. Verify the restart now completes in ~seconds (Task 4) instead of ~59s, and `journalctl --user -u sibyl-dx-paper` shows healthy cycles.
