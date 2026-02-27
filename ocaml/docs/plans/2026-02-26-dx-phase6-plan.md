# Phase 6: STRATEGY Refactor + Execution Slicing Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Refactor the strategy interface to a closure-based record, add runtime strategy dispatch (delta_hedge/vol_arb), wire Almgren-Chriss execution slicing into the trader loop, and change OB fetching from per-instrument to batch.

**Architecture:** Replace the ad-hoc `on_tick`/`on_fill`/`portfolio_greeks` callback params with a single `strategy` record. Each strategy module exports `create_strategy` returning this record. The trader collects all orderbooks first, then calls `strategy.on_tick` once per cycle. Large orders are auto-sliced via Almgren-Chriss.

**Tech Stack:** OCaml 5.1+, Jane Street Core/Async, Alcotest, Dune 3.0

**Build/test commands:**
```bash
eval $(opam env) && dune build    # Must pass after every task
eval $(opam env) && dune test     # Must pass after every task
```

**Current state:** 244 tests passing, 4,861 lib LOC, 24 test files.

---

## Task 1: Rewrite `strategy_intf.ml` — Strategy Record Type

**Files:**
- Modify: `lib/trading/strategy_intf.ml`

**What:** Replace the unused `STRATEGY` module type with a concrete `strategy` record. Keep the existing `signal` type.

**Code — full file replacement:**

```ocaml
(** Strategy interface — closure-based strategy record.

    Each strategy module exports [create_strategy] which returns this record.
    State is encapsulated in closures — the trader never sees it. *)

open! Core
open Sibyl_contract.Instrument

(** A trading signal produced by a strategy. *)
type signal =
  { instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; reason : string
  }
[@@deriving sexp]

(** A strategy instance. State lives inside the closures. *)
type strategy =
  { name : string
  ; on_tick : orderbook list -> signal list
  ; on_fill : fill -> unit
  ; portfolio_greeks : unit -> Sibyl_contract.Greeks.t
  }
```

**Verify:**
```bash
eval $(opam env) && dune build
```

Build will fail because `trader.ml`, `test_trader_strategy.ml`, `test_vol_arb.ml`, and `main.ml` reference `STRATEGY` or the old `on_tick` signatures. That's expected — we fix them in subsequent tasks.

**Do NOT run `dune test` yet.** We need Tasks 2-5 to complete the refactor before tests pass again.

**Commit:** Do NOT commit yet — this task is part of an atomic refactor batch (Tasks 1-5).

---

## Task 2: Add `create_strategy` to `delta_hedge.ml`

**Files:**
- Modify: `lib/trading/delta_hedge.ml`

**What:** Add a `create_strategy` function that returns a `Strategy_intf.strategy` record. Keep all existing functions (they're used in tests).

**Append this after the existing `name` definition (after line 117):**

```ocaml
(** Create a strategy record with encapsulated state.
    The returned closures capture a mutable ref to delta hedge state. *)
let create_strategy
  ~(config : config)
  ~(positions : position list)
  ~(spot_price : float)
  : Strategy_intf.strategy
  =
  let state = ref (create config ~positions ~spot_price) in
  { Strategy_intf.name
  ; on_tick = (fun orderbooks ->
      (* Delta hedge only cares about the hedge instrument's orderbook *)
      let ob_opt = List.find orderbooks ~f:(fun ob ->
        [%compare.equal: instrument] ob.instrument config.hedge_instrument) in
      match ob_opt with
      | None -> []
      | Some ob ->
        let signals, new_state = on_tick !state ob in
        state := new_state;
        signals)
  ; on_fill = (fun fill ->
      state := on_fill !state fill)
  ; portfolio_greeks = (fun () ->
      (!state).portfolio.aggregate)
  }
```

**Verify:**
```bash
eval $(opam env) && dune build   # May still fail due to trader.ml — that's OK
```

**Do NOT commit yet.**

---

## Task 3: Add `create_strategy` to `vol_arb.ml`

**Files:**
- Modify: `lib/trading/vol_arb.ml`

**What:** Add a `create_strategy` function that returns a `Strategy_intf.strategy` record.

**Append after the existing `name` definition (after line 315):**

```ocaml
(** Create a strategy record with encapsulated state.
    Vol arb needs the full orderbook list (options chain + perp). *)
let create_strategy
  ~(config : config)
  ~(spot_price : float)
  : Strategy_intf.strategy
  =
  let state = ref (create config ~spot_price) in
  { Strategy_intf.name
  ; on_tick = (fun orderbooks ->
      let signals, new_state = on_tick !state orderbooks in
      state := new_state;
      signals)
  ; on_fill = (fun fill ->
      state := on_fill !state fill)
  ; portfolio_greeks = (fun () ->
      (* Vol arb doesn't maintain a Portfolio.t — return zero *)
      Sibyl_contract.Greeks.zero)
  }
```

**Verify:**
```bash
eval $(opam env) && dune build   # May still fail due to trader.ml
```

**Do NOT commit yet.**

---

## Task 4: Refactor `trader.ml` — Strategy Record + Batch OB + Execution Slicing

**Files:**
- Modify: `lib/trading/trader.ml`

**What:** This is the core refactor. Three changes:
1. Replace `on_tick`/`on_fill`/`portfolio_greeks` params with single `strategy` param
2. Batch orderbook collection: fetch ALL orderbooks first, then call `strategy.on_tick` once
3. Add execution slicing queue (Almgren-Chriss)

**Full file replacement for `lib/trading/trader.ml`:**

```ocaml
(** Async trading loop — exchange-parameterized functor.

    Orchestrates the poll cycle:
    1. Fetch ALL orderbooks for subscribed instruments
    2. Check kill switch / risk limits
    3. Run strategy.on_tick with collected orderbooks → signals
    4. Slice large orders via Almgren-Chriss if configured
    5. Execute signals (or pending slices) via exchange client
    6. Call strategy.on_fill for each fill

    Architecture mirrors Sibyl's LiveTrader.run(). *)

open! Core
open! Async
open Sibyl_contract.Instrument

(** Cycle result for monitoring. *)
type cycle_result =
  { orderbook_ok : bool
  ; signals_generated : int
  ; orders_placed : int
  ; errors : string list
  }

(** A pending execution slice from Almgren-Chriss scheduling. *)
type pending_slice =
  { instrument : instrument
  ; side : side
  ; price_cents : int
  ; remaining : int list    (** Quantities for future cycles *)
  ; reason : string
  }

(** Trading loop functor — parameterized over any EXCHANGE. *)
module Make (E : Sibyl_exchange.Exchange_intf.EXCHANGE) = struct

  type state =
    { conn : E.connection
    ; mutable cycle_count : int
    ; mutable total_orders : int
    ; mutable running : bool
    ; mutable pending_slices : pending_slice list
    }

  (** Create initial state from a connection. *)
  let create_state conn =
    { conn
    ; cycle_count = 0
    ; total_orders = 0
    ; running = true
    ; pending_slices = []
    }

  (** Execute a single signal by placing an order. *)
  let execute_signal state (sig_ : Strategy_intf.signal) =
    let order =
      { id = ""
      ; instrument = sig_.instrument
      ; side = sig_.side
      ; price_cents = sig_.price_cents
      ; quantity = sig_.quantity
      ; filled_quantity = 0
      ; status = Pending
      ; created_at = Time_ns.now ()
      }
    in
    let%bind result = E.place_order state.conn order in
    match result with
    | Ok filled ->
      state.total_orders <- state.total_orders + 1;
      return (Ok filled)
    | Error e ->
      return (Error e)

  (** Collect orderbooks for all instruments. Returns (orderbooks, errors). *)
  let collect_orderbooks state ~instruments =
    let obs = ref [] in
    let errors = ref [] in
    let%bind () =
      Deferred.List.iter ~how:`Sequential instruments ~f:(fun inst ->
        let%bind ob_result = E.get_orderbook state.conn inst in
        (match ob_result with
         | Ok ob -> obs := ob :: !obs
         | Error e -> errors := e :: !errors);
        return ())
    in
    return (List.rev !obs, List.rev !errors)

  (** Schedule a large order into slices using Almgren-Chriss. *)
  let schedule_slices (exec_config : Almgren_chriss.config) (sig_ : Strategy_intf.signal)
    : Strategy_intf.signal * pending_slice option
    =
    if sig_.quantity <= exec_config.Almgren_chriss.slice_threshold then
      (sig_, None)
    else
      let ac_config : Almgren_chriss.config =
        { risk_aversion = exec_config.risk_aversion
        ; temporary_impact = exec_config.temporary_impact
        ; permanent_impact = exec_config.permanent_impact
        ; volatility = exec_config.volatility
        ; n_steps = exec_config.n_steps
        }
      in
      let slices = Almgren_chriss.schedule ac_config ~total_quantity:sig_.quantity in
      match slices with
      | [] -> (sig_, None)
      | first :: rest ->
        let first_signal =
          { sig_ with
            quantity = first.quantity
          ; reason = sprintf "%s [slice 1/%d]" sig_.reason (List.length slices)
          }
        in
        let pending =
          if List.is_empty rest then None
          else
            Some { instrument = sig_.instrument
                 ; side = sig_.side
                 ; price_cents = sig_.price_cents
                 ; remaining = List.map rest ~f:(fun s -> s.quantity)
                 ; reason = sig_.reason
                 }
        in
        (first_signal, pending)

  (** Pop next slice from pending queue for an instrument, or None. *)
  let pop_pending_slice state ~instrument =
    let found = ref None in
    let updated =
      List.filter_map state.pending_slices ~f:(fun ps ->
        if Option.is_some !found then Some ps
        else if [%compare.equal: instrument] ps.instrument instrument then (
          match ps.remaining with
          | [] ->
            found := None;
            None  (* exhausted — remove *)
          | qty :: rest ->
            found := Some (ps, qty);
            if List.is_empty rest then None
            else Some { ps with remaining = rest })
        else Some ps)
    in
    state.pending_slices <- updated;
    !found

  (** Run one strategy cycle with full risk pipeline.

      Flow: kill_switch → VPIN → collect OBs → on_tick → risk checks →
            position limits → VPIN scale → execute → on_fill *)
  let run_strategy_cycle
    state
    ~instruments
    ~(strategy : Strategy_intf.strategy)
    ~(kill_switch : Sibyl_risk.Kill_switch.t)
    ~(risk_limits : Sibyl_risk.Greeks_risk.limits)
    ?(bridge : Sibyl_ipc.Bridge.t option)
    ?(position_limits : Sibyl_risk.Position_limits.config option)
    ?(get_margin : (unit -> int) option)
    ?(vpin : Sibyl_risk.Vpin.t option)
    ?(execution_config : Almgren_chriss.config option)
    ()
    =
    (* IPC: check halt sentinel from other system *)
    (match bridge with
     | Some b ->
       (match Sibyl_ipc.Bridge.read_halt b with
        | Ok (Some halt) when halt.halted ->
          Sibyl_risk.Kill_switch.trip kill_switch
            ~reason:(sprintf "IPC halt from %s: %s" halt.source halt.reason)
        | _ -> ())
     | None -> ());
    (* Layer 1: kill switch *)
    match Sibyl_risk.Kill_switch.check kill_switch with
    | Error reason ->
      (* Kill switch tripped — clear pending slices *)
      state.pending_slices <- [];
      return
        { orderbook_ok = true
        ; signals_generated = 0
        ; orders_placed = 0
        ; errors = [ sprintf "KILLED: %s" reason ]
        }
    | Ok () ->
      (* Layer 2.5: VPIN toxicity check *)
      let vpin_blocked, vpin_scale = match vpin with
        | None -> (false, 1.0)
        | Some v ->
          let result = Sibyl_risk.Vpin.check v in
          if not result.approved then (true, 0.0)
          else (false, result.scale)
      in
      if vpin_blocked then
        (* VPIN toxic — pause but DON'T clear pending slices *)
        return
          { orderbook_ok = true; signals_generated = 0
          ; orders_placed = 0
          ; errors = [ "VPIN: toxic order flow, blocking" ] }
      else
      (* Collect all orderbooks *)
      let%bind orderbooks, ob_errors = collect_orderbooks state ~instruments in
      let ob_ok = List.is_empty ob_errors in
      let errors = ref ob_errors in
      let orders_total = ref 0 in
      (* Generate signals from strategy *)
      let signals = strategy.on_tick orderbooks in
      let signals_total = List.length signals in
      (* Merge new signals with pending slices.
         New signals for an instrument replace its pending slices. *)
      let new_instruments =
        List.map signals ~f:(fun s -> s.instrument)
        |> List.dedup_and_sort ~compare:compare_instrument
      in
      state.pending_slices <- List.filter state.pending_slices ~f:(fun ps ->
        not (List.exists new_instruments ~f:(fun inst ->
          [%compare.equal: instrument] inst ps.instrument)));
      (* Apply execution slicing to new signals *)
      let to_execute =
        List.concat_map signals ~f:(fun sig_ ->
          match execution_config with
          | None -> [ sig_ ]
          | Some ec ->
            let first, pending_opt = schedule_slices ec sig_ in
            Option.iter pending_opt ~f:(fun ps ->
              state.pending_slices <- ps :: state.pending_slices);
            [ first ])
      in
      (* Also execute any pending slices from previous cycles *)
      let pending_signals =
        List.filter_map instruments ~f:(fun inst ->
          match pop_pending_slice state ~instrument:inst with
          | None -> None
          | Some (ps, qty) ->
            Some Strategy_intf.{ instrument = ps.instrument
                               ; side = ps.side
                               ; price_cents = ps.price_cents
                               ; quantity = qty
                               ; reason = sprintf "%s [slice cont.]" ps.reason
                               })
      in
      let all_signals = to_execute @ pending_signals in
      (* Execute all signals through risk pipeline *)
      let%bind () =
        Deferred.List.iter ~how:`Sequential all_signals ~f:(fun (sig_ : Strategy_intf.signal) ->
          (* Risk check: would this signal's execution violate Greeks limits? *)
          let greeks = strategy.portfolio_greeks () in
          let violations =
            Sibyl_risk.Greeks_risk.check_greeks greeks risk_limits
          in
          if not (List.is_empty violations)
          then (
            let msg =
              sprintf "risk violation for %s: %s"
                sig_.reason
                (String.concat ~sep:", "
                   (List.map violations ~f:(fun v ->
                      Sexp.to_string_hum (Sibyl_risk.Greeks_risk.sexp_of_violation v))))
            in
            errors := msg :: !errors;
            return ())
          else
            (* Position limits check (if configured) *)
            let%bind pos_limit_result =
              match position_limits with
              | None -> return (Some sig_.quantity)
              | Some plc ->
                let%bind pos_res = E.get_positions state.conn in
                let positions = match pos_res with Ok p -> p | Error _ -> [] in
                let%bind bal_res = E.get_balance state.conn in
                let equity = match bal_res with
                  | Ok b -> b.total_equity_cents | Error _ -> 0 in
                let avail_margin =
                  match get_margin with
                  | Some f -> f ()
                  | None ->
                    (match bal_res with
                     | Ok b -> b.available_cents | Error _ -> 0)
                in
                let order : order =
                  { id = ""; instrument = sig_.instrument; side = sig_.side
                  ; price_cents = sig_.price_cents; quantity = sig_.quantity
                  ; filled_quantity = 0; status = Pending
                  ; created_at = Time_ns.now () }
                in
                let result =
                  Sibyl_risk.Position_limits.check plc
                    ~positions ~total_equity_cents:equity
                    ~available_margin_cents:avail_margin ~order
                in
                if result.approved then return (Some result.allowed_quantity)
                else (
                  errors := (sprintf "position limit (%s): %s"
                               result.layer result.reason) :: !errors;
                  return None)
            in
            (match pos_limit_result with
             | None -> return ()  (* blocked by position limits *)
             | Some pos_qty ->
              (* Apply VPIN scale to quantity *)
              let exec_qty =
                if Float.(vpin_scale < 1.0) then
                  Int.max 1 (Float.to_int (Float.round_nearest
                    (Float.of_int pos_qty *. vpin_scale)))
                else pos_qty
              in
              let%bind exec_result = execute_signal state
                { instrument = sig_.instrument
                ; side = sig_.side
                ; price_cents = sig_.price_cents
                ; quantity = exec_qty
                ; reason = sig_.reason
                }
              in
              (match exec_result with
               | Ok filled ->
                 orders_total := !orders_total + 1;
                 Sibyl_risk.Kill_switch.record_success kill_switch;
                 let fill : fill =
                   { order_id = filled.id
                   ; instrument = filled.instrument
                   ; side = filled.side
                   ; price_cents = filled.price_cents
                   ; quantity = filled.filled_quantity
                   ; timestamp = Time_ns.now ()
                   ; fee_cents = 0
                   }
                 in
                 strategy.on_fill fill;
                 (* Feed fills into VPIN estimator for toxicity tracking *)
                 (match vpin with
                  | Some v ->
                    Sibyl_risk.Vpin.update v
                      ~price_cents:fill.price_cents
                      ~volume:fill.quantity
                      ~side:(Some fill.side)
                  | None -> ());
                 return ()
               | Error e ->
                 ignore (Sibyl_risk.Kill_switch.record_error kill_switch : Sibyl_risk.Kill_switch.event option);
                 errors := e :: !errors;
                 return ())))
      in
      state.cycle_count <- state.cycle_count + 1;
      return
        { orderbook_ok = ob_ok
        ; signals_generated = signals_total
        ; orders_placed = !orders_total
        ; errors = List.rev !errors
        }

  (** Strategy-aware trading loop with kill switch, risk checks, and checkpointing.

      Mirrors Sibyl's LiveTrader.run() pattern. *)
  let run_with_strategy
    state
    ~instruments
    ~(strategy : Strategy_intf.strategy)
    ~(kill_switch : Sibyl_risk.Kill_switch.t)
    ~(risk_limits : Sibyl_risk.Greeks_risk.limits)
    ~interval
    ?(on_cycle = fun _result -> return ())
    ?(on_checkpoint = fun () -> return ())
    ?(bridge : Sibyl_ipc.Bridge.t option)
    ?(position_limits : Sibyl_risk.Position_limits.config option)
    ?(get_margin : (unit -> int) option)
    ?(vpin : Sibyl_risk.Vpin.t option)
    ?(execution_config : Almgren_chriss.config option)
    ()
    =
    Deferred.repeat_until_finished () (fun () ->
      if not state.running
      then return (`Finished ())
      else (
        let%bind result =
          run_strategy_cycle state ~instruments ~strategy ~kill_switch ~risk_limits
            ?bridge ?position_limits ?get_margin ?vpin ?execution_config ()
        in
        let%bind () = on_cycle result in
        let%bind () = on_checkpoint () in
        (* IPC: write heartbeat *)
        (match bridge with
         | Some b -> ignore (Sibyl_ipc.Bridge.write_heartbeat b : (unit, string) Result.t)
         | None -> ());
        let%bind () = after interval in
        return (`Repeat ())))

  (** Run one poll cycle: fetch data → generate signals → execute.
      Simple version without risk checks (kept for backward compat). *)
  let run_cycle state ~instruments ~strategy =
    let errors = ref [] in
    let orders_total = ref 0 in
    let%bind orderbooks, ob_errors = collect_orderbooks state ~instruments in
    errors := ob_errors;
    let ob_ok = List.is_empty ob_errors in
    let signals = strategy.on_tick orderbooks in
    let signals_total = List.length signals in
    let%bind () =
      Deferred.List.iter ~how:`Sequential signals ~f:(fun sig_ ->
        let%bind exec_result = execute_signal state sig_ in
        (match exec_result with
         | Ok _filled ->
           orders_total := !orders_total + 1
         | Error e ->
           errors := e :: !errors);
        return ())
    in
    state.cycle_count <- state.cycle_count + 1;
    return
      { orderbook_ok = ob_ok
      ; signals_generated = signals_total
      ; orders_placed = !orders_total
      ; errors = List.rev !errors
      }

  (** Main trading loop.
      Polls at [interval], calls strategy each cycle.
      Runs until [state.running] is set to false. *)
  let run state ~instruments ~strategy ~interval
      ?(on_cycle = fun _result -> return ()) () =
    Deferred.repeat_until_finished () (fun () ->
      if not state.running
      then return (`Finished ())
      else (
        let%bind result = run_cycle state ~instruments ~strategy in
        let%bind () = on_cycle result in
        let%bind () = after interval in
        return (`Repeat ())))

  (** Stop the trading loop gracefully. *)
  let stop state =
    state.running <- false

  (** Get pending slice count (for monitoring/testing). *)
  let pending_slice_count state =
    List.length state.pending_slices

  (** Clear all pending slices (for emergency stop). *)
  let clear_pending_slices state =
    state.pending_slices <- []
end
```

**Key changes from current code:**
- `run_strategy_cycle` now takes `~strategy` instead of `~on_tick ~on_fill ~portfolio_greeks`
- OBs are collected in batch first via `collect_orderbooks`, then `strategy.on_tick` called once
- Execution slicing: `schedule_slices` + `pop_pending_slice` + `pending_slices` in state
- `run_cycle` (simple loop) also takes `~strategy` instead of `~strategy:callback`
- Kill switch clears pending slices; VPIN blocks but preserves them
- New signals for same instrument replace pending slices

**Verify:**
```bash
eval $(opam env) && dune build   # Should compile now (strategy_intf + delta_hedge + vol_arb + trader all updated)
```

**Do NOT commit yet** — tests still need updating.

---

## Task 5: Update `test_trader_strategy.ml` for Strategy Record

**Files:**
- Modify: `test/test_trader_strategy.ml`

**What:** Update all 7 existing tests to use `strategy` record instead of `on_tick`/`on_fill`/`portfolio_greeks` callbacks. Add 5 new tests for execution slicing.

**Full file replacement:**

```ocaml
(** Tests for trader loop with strategy integration (kill switch, risk checks, slicing). *)

open! Core
open! Async
open Sibyl_contract.Instrument

let run_async f = Thread_safe.block_on_async_exn f

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

module PaperTrader = Sibyl_trading.Trader.Make(Sibyl_exchange.Paper)

let make_ob () =
  { instrument = btc_perp
  ; bids = [ { price_cents = 9500_00; quantity = 100 } ]
  ; asks = [ { price_cents = 9510_00; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

(** Build a trivial strategy that returns [signals] on every tick. *)
let make_strategy ?(fill_cb = fun _ -> ()) signals =
  Sibyl_trading.Strategy_intf.
    { name = "test"
    ; on_tick = (fun _obs -> signals)
    ; on_fill = fill_cb
    ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
    }

(* ── Kill switch blocks everything ─────────── *)

let test_kill_switch_blocks () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    Sibyl_risk.Kill_switch.trip kill_switch ~reason:"test halt";
    let tick_called = ref false in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ -> tick_called := true; [])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      } in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check bool) "tick not called" false !tick_called;
    Alcotest.(check int) "1 error" 1 (List.length result.errors);
    Alcotest.(check bool) "contains KILLED" true
      (String.is_prefix (List.hd_exn result.errors) ~prefix:"KILLED");
    return ())

(* ── Risk violation blocks signal ──────────── *)

let test_risk_violation_blocks () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits : Sibyl_risk.Greeks_risk.limits =
      { max_abs_delta = 0.001; max_abs_gamma = 50.0
      ; max_abs_vega = 10000.0; max_concentration = 0.30 } in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ ->
          [ { instrument = btc_perp; side = Buy; price_cents = 9510_00
            ; quantity = 1; reason = "test" } ])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () ->
          Sibyl_contract.Greeks.{ delta = 50.0; gamma = 0.0; theta = 0.0
                                ; vega = 0.0; rho = 0.0 })
      } in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check int) "1 signal generated" 1 result.signals_generated;
    Alcotest.(check int) "0 orders placed" 0 result.orders_placed;
    Alcotest.(check bool) "has risk error" true
      (List.exists result.errors ~f:(fun e ->
         String.is_substring e ~substring:"risk violation"));
    return ())

(* ── Normal cycle: strategy called ── *)

let test_normal_cycle () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let tick_called = ref false in
    let fill_called = ref false in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _obs ->
          tick_called := true;
          [ { instrument = btc_perp; side = Buy; price_cents = 9510_00
            ; quantity = 1; reason = "test signal" } ])
      ; on_fill = (fun _ -> fill_called := true)
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      } in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check bool) "tick called" true !tick_called;
    Alcotest.(check bool) "fill called" true !fill_called;
    Alcotest.(check int) "1 signal" 1 result.signals_generated;
    Alcotest.(check int) "1 order" 1 result.orders_placed;
    Alcotest.(check int) "0 errors" 0 (List.length result.errors);
    return ())

(* ── Checkpoint callback invoked ───────────── *)

let test_checkpoint_callback () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let checkpoint_called = ref false in
    let strategy = make_strategy [] in
    let cycle_count = ref 0 in
    let on_cycle _result =
      cycle_count := !cycle_count + 1;
      if !cycle_count >= 1 then PaperTrader.stop state;
      return ()
    in
    let on_checkpoint () =
      checkpoint_called := true;
      return ()
    in
    let%bind () =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(Time_float.Span.of_sec 0.001)
        ~on_cycle ~on_checkpoint ()
    in
    Alcotest.(check bool) "checkpoint called" true !checkpoint_called;
    Alcotest.(check int) "1 cycle" 1 !cycle_count;
    return ())

(* ── Empty instruments ─────────────────────── *)

let test_empty_instruments () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy [] in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check int) "0 signals" 0 result.signals_generated;
    Alcotest.(check int) "0 orders" 0 result.orders_placed;
    Alcotest.(check int) "0 errors" 0 (List.length result.errors);
    return ())

(* ── Multiple instruments — on_tick gets all OBs ── *)

let test_multiple_instruments () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let eth_perp = Future
      { underlying = "ETH"; expiry = Perpetual
      ; multiplier = 1; tick_size_cents = 1; exchange = Deribit } in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    Sibyl_exchange.Paper.inject_orderbook conn
      { instrument = eth_perp
      ; bids = [ { price_cents = 3500_00; quantity = 50 } ]
      ; asks = [ { price_cents = 3510_00; quantity = 50 } ]
      ; timestamp = Time_ns.now () };
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let obs_received = ref 0 in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun obs ->
          obs_received := List.length obs;
          [])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      } in
    let%bind _result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp; eth_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    (* on_tick receives ALL orderbooks at once *)
    Alcotest.(check int) "2 orderbooks" 2 !obs_received;
    return ())

(* ── Fill creates correct fill record ──────── *)

let test_fill_record () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let received_fill = ref None in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ ->
          [ { instrument = btc_perp; side = Buy; price_cents = 9510_00
            ; quantity = 2; reason = "test" } ])
      ; on_fill = (fun fill -> received_fill := Some fill)
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      } in
    let%bind _result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    (match !received_fill with
     | Some fill ->
       Alcotest.(check bool) "buy side" true (equal_side fill.side Buy);
       Alcotest.(check int) "qty 2" 2 fill.quantity;
       Alcotest.(check bool) "has order_id" true
         (String.is_prefix fill.order_id ~prefix:"PAPER-")
     | None -> Alcotest.fail "no fill received");
    return ())

(* ── Execution slicing: small order not sliced ── *)

let test_small_order_no_slice () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 5; reason = "small order" } ] in
    let exec_config : Sibyl_trading.Almgren_chriss.config =
      { risk_aversion = 1e-6; temporary_impact = 0.1
      ; permanent_impact = 0.01; volatility = 0.02; n_steps = 5
      ; slice_threshold = 10 } in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    (* qty 5 < threshold 10, so no slicing *)
    Alcotest.(check int) "1 order" 1 result.orders_placed;
    Alcotest.(check int) "no pending" 0 (PaperTrader.pending_slice_count state);
    return ())

(* ── Execution slicing: large order gets sliced ── *)

let test_large_order_sliced () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 20; reason = "large order" } ] in
    let exec_config : Sibyl_trading.Almgren_chriss.config =
      { risk_aversion = 1e-6; temporary_impact = 0.1
      ; permanent_impact = 0.01; volatility = 0.02; n_steps = 5
      ; slice_threshold = 10 } in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    (* First slice executed, rest queued *)
    Alcotest.(check int) "1 order" 1 result.orders_placed;
    Alcotest.(check bool) "has pending" true
      (PaperTrader.pending_slice_count state > 0);
    return ())

(* ── Pending slices drain across cycles ── *)

let test_slices_drain () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    (* First cycle: generate large order *)
    let first_cycle = ref true in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ ->
          if !first_cycle then (
            first_cycle := false;
            [ { Sibyl_trading.Strategy_intf.instrument = btc_perp; side = Buy
              ; price_cents = 9510_00; quantity = 20; reason = "large" } ])
          else [])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      } in
    let exec_config : Sibyl_trading.Almgren_chriss.config =
      { risk_aversion = 1e-6; temporary_impact = 0.1
      ; permanent_impact = 0.01; volatility = 0.02; n_steps = 3
      ; slice_threshold = 10 } in
    (* Cycle 1: first slice + queue remaining *)
    let%bind _ =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    let pending_after_1 = PaperTrader.pending_slice_count state in
    (* Cycle 2: drain one more slice *)
    let%bind _ =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    let pending_after_2 = PaperTrader.pending_slice_count state in
    Alcotest.(check bool) "pending decreased"
      true (pending_after_2 < pending_after_1);
    return ())

(* ── Kill switch clears pending slices ── *)

let test_kill_clears_slices () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 20; reason = "large" } ] in
    let exec_config : Sibyl_trading.Almgren_chriss.config =
      { risk_aversion = 1e-6; temporary_impact = 0.1
      ; permanent_impact = 0.01; volatility = 0.02; n_steps = 5
      ; slice_threshold = 10 } in
    (* Cycle 1: generate slices *)
    let%bind _ =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    Alcotest.(check bool) "has pending" true
      (PaperTrader.pending_slice_count state > 0);
    (* Trip kill switch *)
    Sibyl_risk.Kill_switch.trip kill_switch ~reason:"emergency";
    let%bind _ =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    Alcotest.(check int) "pending cleared" 0
      (PaperTrader.pending_slice_count state);
    return ())

(* ── New signal replaces pending slices ── *)

let test_new_signal_replaces_pending () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let cycle = ref 0 in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ ->
          cycle := !cycle + 1;
          (* Every cycle generates a new large order *)
          [ { Sibyl_trading.Strategy_intf.instrument = btc_perp; side = Buy
            ; price_cents = 9510_00; quantity = 20
            ; reason = sprintf "order-%d" !cycle } ])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      } in
    let exec_config : Sibyl_trading.Almgren_chriss.config =
      { risk_aversion = 1e-6; temporary_impact = 0.1
      ; permanent_impact = 0.01; volatility = 0.02; n_steps = 5
      ; slice_threshold = 10 } in
    (* Cycle 1 *)
    let%bind _ =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    let pending_1 = PaperTrader.pending_slice_count state in
    (* Cycle 2: new signal should replace old pending *)
    let%bind _ =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    let pending_2 = PaperTrader.pending_slice_count state in
    (* Should have same number of pending (replaced, not accumulated) *)
    Alcotest.(check int) "replaced not accumulated" pending_1 pending_2;
    return ())

(* ── Delta hedge create_strategy ── *)

let test_delta_hedge_strategy_record () =
  let strategy = Sibyl_trading.Delta_hedge.create_strategy
    ~config:{ tolerance = 0.5; hedge_instrument = btc_perp
            ; max_hedge_lots = 10; rate = 0.05; vol_override = Some 0.65 }
    ~positions:[] ~spot_price:95000.0 in
  Alcotest.(check string) "name" "delta_hedge" strategy.name;
  let signals = strategy.on_tick [] in
  Alcotest.(check int) "no signals empty OB" 0 (List.length signals)

(* ── Vol arb create_strategy ── *)

let test_vol_arb_strategy_record () =
  let strategy = Sibyl_trading.Vol_arb.create_strategy
    ~config:{ entry_z = 2.0; exit_z = 0.5; max_lots = 5; refit_ticks = 10
            ; instrument = btc_perp; rate = 0.05 }
    ~spot_price:95000.0 in
  Alcotest.(check string) "name" "vol_arb" strategy.name;
  let signals = strategy.on_tick [] in
  Alcotest.(check int) "no signals no surface" 0 (List.length signals)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "trader_strategy"
    [ ( "kill_switch"
      , [ Alcotest.test_case "blocks" `Quick test_kill_switch_blocks ] )
    ; ( "risk"
      , [ Alcotest.test_case "violation_blocks" `Quick test_risk_violation_blocks ] )
    ; ( "normal"
      , [ Alcotest.test_case "cycle" `Quick test_normal_cycle
        ; Alcotest.test_case "checkpoint" `Quick test_checkpoint_callback
        ; Alcotest.test_case "fill_record" `Quick test_fill_record
        ] )
    ; ( "edge"
      , [ Alcotest.test_case "empty_instruments" `Quick test_empty_instruments
        ; Alcotest.test_case "multiple_instruments" `Quick test_multiple_instruments
        ] )
    ; ( "slicing"
      , [ Alcotest.test_case "small_no_slice" `Quick test_small_order_no_slice
        ; Alcotest.test_case "large_sliced" `Quick test_large_order_sliced
        ; Alcotest.test_case "drain" `Quick test_slices_drain
        ; Alcotest.test_case "kill_clears" `Quick test_kill_clears_slices
        ; Alcotest.test_case "replace_pending" `Quick test_new_signal_replaces_pending
        ] )
    ; ( "strategy_record"
      , [ Alcotest.test_case "delta_hedge" `Quick test_delta_hedge_strategy_record
        ; Alcotest.test_case "vol_arb" `Quick test_vol_arb_strategy_record
        ] )
    ]
```

**Verify:**
```bash
eval $(opam env) && dune build && dune test
```

All tests should pass. If there are compilation errors, fix them — the most likely issue is `Almgren_chriss.config` needing the `slice_threshold` field which already exists in the schema but needs to be passed through.

**Commit all Tasks 1-5 together:**
```bash
git add lib/trading/strategy_intf.ml lib/trading/delta_hedge.ml lib/trading/vol_arb.ml \
  lib/trading/trader.ml test/test_trader_strategy.ml
git commit -m "Refactor strategy interface to closure record + execution slicing

- Replace unused STRATEGY module type with concrete strategy record
- Delta_hedge.create_strategy + Vol_arb.create_strategy adapters
- Batch OB collection: fetch all then on_tick once per cycle
- Almgren-Chriss execution slicing queue in trader state
- Kill switch clears pending slices; VPIN pauses but preserves
- 14 tests (7 updated + 5 slicing + 2 strategy record)"
```

---

## Task 6: Refactor `main.ml` — Strategy Dispatch

**Files:**
- Modify: `bin/main.ml`

**What:** Replace the hardcoded delta_hedge closure wiring with strategy dispatch via `config.strategy.name`. Remove ~80 lines of boilerplate.

**Changes to `paper_command`** (the async block starting around line 270):

Replace the section from "Get delta hedge config" through "Strategy callbacks" (lines 270-411) with:

```ocaml
           (* Build strategy based on config *)
           let%bind pos_result = Sibyl_exchange.Paper.get_positions paper_conn in
           let positions = match pos_result with Ok p -> p | Error _ -> [] in
           let strategy =
             match config.strategy.name with
             | "delta_hedge" ->
               let dh_config =
                 Option.value config.strategy.delta_hedge
                   ~default:Sibyl_config.Schema.default_delta_hedge
               in
               let hedge_instrument =
                 match Sibyl_exchange.Deribit.parse_instrument_name
                         dh_config.hedge_instrument with
                 | Some inst -> inst
                 | None ->
                   Future { underlying = "BTC"; expiry = Perpetual
                          ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }
               in
               Sibyl_trading.Delta_hedge.create_strategy
                 ~config:{ tolerance = dh_config.hedge_tolerance
                         ; hedge_instrument
                         ; max_hedge_lots = dh_config.max_hedge_lots
                         ; rate = config.rate
                         ; vol_override = None }
                 ~positions ~spot_price:0.0
             | "vol_arb" ->
               let va_config =
                 Option.value config.strategy.vol_arb
                   ~default:Sibyl_config.Schema.default_vol_arb
               in
               let hedge_instrument =
                 match Sibyl_exchange.Deribit.parse_instrument_name
                         va_config.hedge_instrument with
                 | Some inst -> inst
                 | None ->
                   Future { underlying = "BTC"; expiry = Perpetual
                          ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }
               in
               Sibyl_trading.Vol_arb.create_strategy
                 ~config:{ entry_z = va_config.entry_z
                         ; exit_z = va_config.exit_z
                         ; max_lots = va_config.max_lots
                         ; refit_ticks = va_config.refit_ticks
                         ; instrument = hedge_instrument
                         ; rate = config.rate }
                 ~spot_price:0.0
             | name ->
               Core.eprintf "  Unknown strategy: %s, defaulting to delta_hedge\n" name;
               Sibyl_trading.Delta_hedge.create_strategy
                 ~config:{ tolerance = 0.5
                         ; hedge_instrument =
                             Future { underlying = "BTC"; expiry = Perpetual
                                    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }
                         ; max_hedge_lots = 10; rate = config.rate; vol_override = None }
                 ~positions ~spot_price:0.0
           in
```

Also replace the `on_tick`/`on_fill`/`portfolio_greeks` closures and the `PaperTrader.run_with_strategy` call. The call becomes:

```ocaml
           let%bind () =
             PaperTrader.run_with_strategy trader_state
               ~instruments ~strategy ~kill_switch ~risk_limits
               ~interval ~on_cycle ~on_checkpoint ~bridge
               ~position_limits ?vpin ?execution_config ()
           in
```

Where `interval` is parsed from the strategy config:
```ocaml
           let interval =
             let dh = Option.value config.strategy.delta_hedge
               ~default:Sibyl_config.Schema.default_delta_hedge in
             Time_float.Span.of_sec dh.rebalance_interval_s
           in
```

The `on_cycle` and `on_checkpoint` callbacks stay largely the same, but `on_cycle` needs to use `strategy.portfolio_greeks ()` instead of `(!dh_state).portfolio.net_delta`:

```ocaml
           let on_cycle (result : Sibyl_trading.Trader.cycle_result) =
             let greeks = strategy.portfolio_greeks () in
             Sibyl_trading.Log.log_cycle logger
               ~cycle:trader_state.cycle_count
               ~signals:result.signals_generated
               ~orders:result.orders_placed
               ~errors:result.errors
               ~net_delta:greeks.delta;
             return ()
           in
```

The live feed spot price injection also changes — instead of updating `dh_state`, wrap the strategy's `on_tick` to inject spot from live feed into paper client before calling the strategy. Actually, the live feed already injects into paper client directly, so the strategy gets updated OBs automatically. Remove the spot injection from `on_tick` closure.

**Verify:**
```bash
eval $(opam env) && dune build && dune test
```

**Commit:**
```bash
git add bin/main.ml
git commit -m "Add strategy dispatch: delta_hedge/vol_arb selectable via config"
```

---

## Task 7: Create `paper_vol_arb.toml` Config

**Files:**
- Create: `configs/paper_vol_arb.toml`

**Content:**

```toml
# Sibyl-DX Paper Vol Arb Configuration
#
# Usage: sibyl-dx paper -config configs/paper_vol_arb.toml

[general]
instruments = ["BTC-PERPETUAL", "BTC-28MAR26-90000-C", "BTC-28MAR26-95000-C", "BTC-28MAR26-100000-C", "BTC-28MAR26-105000-C", "BTC-28MAR26-110000-C", "BTC-28MAR26-90000-P", "BTC-28MAR26-95000-P", "BTC-28MAR26-100000-P"]
checkpoint_path = "data/dx_paper_vol_arb_checkpoint.json"
log_level = "info"
log_path = "data/dx_paper_vol_arb.jsonl"
rate = 0.05

[exchange]
paper_mode = true
testnet = true

[risk]
max_abs_delta = 100.0
max_abs_gamma = 50.0
max_abs_vega = 10000.0
max_concentration = 0.30
initial_balance_cents = 1000000

[strategy]
name = "vol_arb"

[vol_arb]
entry_z = 2.0
exit_z = 0.5
max_lots = 5
refit_ticks = 10
hedge_instrument = "BTC-PERPETUAL"

[delta_hedge]
hedge_tolerance = 0.5
hedge_instrument = "BTC-PERPETUAL"
rebalance_interval_s = 10.0
max_hedge_lots = 10

[execution]
slice_threshold = 10
risk_aversion = 0.000001
temporary_impact = 0.1
permanent_impact = 0.01
volatility = 0.02
n_steps = 5
```

**Verify:**
```bash
eval $(opam env) && dune build && dune test
```

**Commit:**
```bash
git add configs/paper_vol_arb.toml
git commit -m "Add paper vol arb config with options chain + execution slicing"
```

---

## Task 8: Add `slice_threshold` to `Almgren_chriss.config`

**Files:**
- Modify: `lib/trading/almgren_chriss.ml`

**What:** The `config` type in `almgren_chriss.ml` currently has 5 fields (risk_aversion, temporary_impact, permanent_impact, volatility, n_steps). The `slice_threshold` field exists in `schema.ml` but needs to also be in the `Almgren_chriss.config` type so the trader can reference it.

**Check if it's already there.** If `almgren_chriss.ml` config type already has `slice_threshold`, skip this task.

If not, add it:

```ocaml
type config =
  { risk_aversion : float
  ; temporary_impact : float
  ; permanent_impact : float
  ; volatility : float
  ; n_steps : int
  ; slice_threshold : int    (* Orders above this get sliced *)
  }
```

Update the `default_config`:
```ocaml
let default_config =
  { risk_aversion = 1e-6
  ; temporary_impact = 0.1
  ; permanent_impact = 0.01
  ; volatility = 0.02
  ; n_steps = 10
  ; slice_threshold = 10
  }
```

Also update `main.ml` where `execution_config` is built (around line 333) to pass `slice_threshold`:
```ocaml
Some (Sibyl_trading.Almgren_chriss.{
  risk_aversion = ec.risk_aversion
; temporary_impact = ec.temporary_impact
; permanent_impact = ec.permanent_impact
; volatility = ec.volatility
; n_steps = ec.n_steps
; slice_threshold = ec.slice_threshold
})
```

And update `test_almgren_chriss.ml` anywhere `config` is constructed to include `slice_threshold`.

**Verify:**
```bash
eval $(opam env) && dune build && dune test
```

**Commit:**
```bash
git add lib/trading/almgren_chriss.ml test/test_almgren_chriss.ml bin/main.ml
git commit -m "Add slice_threshold to Almgren-Chriss config type"
```

---

## Task 9: Update README + Final Verification

**Files:**
- Modify: `README.md`

**What:** Update module map, test counts, phase history, architecture diagram.

Changes:
- Module map: update trading LOC, total LOC
- Phase 6 entry in phase history
- Architecture diagram: update "Vol arb + delta hedge strategies" line
- Test count: 244 → ~258 (14 new)
- File layout: update descriptions

**Verify (CRITICAL — run clean build):**
```bash
eval $(opam env) && dune clean && dune build && dune test
```

Count tests and verify all pass.

**Commit:**
```bash
git add README.md
git commit -m "Update README for Phase 6: strategy refactor, execution slicing (~258 tests)"
```

---

## Dependency Graph

```
Task 1 (strategy_intf) ─┬─→ Task 4 (trader refactor) ─→ Task 5 (tests) ─→ Task 6 (main.ml) ─→ Task 9 (README)
Task 2 (delta_hedge)  ──┘                                                        ↑
Task 3 (vol_arb)      ──┘                                                 Task 7 (TOML config)
                                                                           Task 8 (A-C slice_threshold)
```

Tasks 1-5 form an atomic batch — they must all complete before tests pass.
Tasks 6-8 are independent of each other but depend on Tasks 1-5.
Task 9 depends on everything.

## Batch Execution Strategy

- **Batch A (Tasks 1-5):** Atomic refactor. Ship together, commit together. ~300 LOC changed.
- **Batch B (Tasks 6-8):** Independent wiring. Can be parallelized. ~100 LOC.
- **Batch C (Task 9):** README + verification.

## Risk Mitigation

The biggest risk is Task 4 (trader.ml rewrite). If tests fail after Task 5:
1. Check `Almgren_chriss.config` has `slice_threshold` field (Task 8 may need to come first)
2. Check `strategy.on_tick` receives `orderbook list` not single `orderbook`
3. Check `run_cycle` (simple version) also uses `~strategy` not callback

If the trader refactor proves too complex, fall back: keep `run_cycle` as-is (callback-based), only refactor `run_strategy_cycle`.
