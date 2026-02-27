(** Async trading loop — exchange-parameterized functor.

    Orchestrates the poll cycle:
    1. Fetch orderbook (or receive via WebSocket)
    2. Check kill switch / risk limits
    3. Run active strategy → signals
    4. Execute approved signals via exchange client
    5. Update positions, Greeks, P&L

    Architecture mirrors Sibyl's LiveTrader.run(). *)

open! Core
open! Async
open Sibyl_contract.Instrument

(** Signal from a strategy: buy/sell with size and price. *)
type signal =
  { instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; reason : string
  }

(** Cycle result for monitoring. *)
type cycle_result =
  { orderbook_ok : bool
  ; signals_generated : int
  ; orders_placed : int
  ; errors : string list
  }

(** Trading loop functor — parameterized over any EXCHANGE. *)
module Make (E : Sibyl_exchange.Exchange_intf.EXCHANGE) = struct

  type state =
    { conn : E.connection
    ; mutable cycle_count : int
    ; mutable total_orders : int
    ; mutable running : bool
    }

  (** Create initial state from a connection. *)
  let create_state conn =
    { conn
    ; cycle_count = 0
    ; total_orders = 0
    ; running = true
    }

  (** Execute a single signal by placing an order. *)
  let execute_signal state (sig_ : signal) =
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

  (** Run one poll cycle: fetch data → generate signals → execute.
      The [strategy] function takes an orderbook and returns signals. *)
  let run_cycle state ~instruments ~strategy =
    let errors = ref [] in
    let signals_total = ref 0 in
    let orders_total = ref 0 in
    let ob_ok = ref true in
    let%bind () =
      Deferred.List.iter ~how:`Sequential instruments ~f:(fun inst ->
        let%bind ob_result = E.get_orderbook state.conn inst in
        match ob_result with
        | Error e ->
          ob_ok := false;
          errors := e :: !errors;
          return ()
        | Ok ob ->
          let signals = strategy ob in
          signals_total := !signals_total + List.length signals;
          Deferred.List.iter ~how:`Sequential signals ~f:(fun sig_ ->
            let%bind exec_result = execute_signal state sig_ in
            (match exec_result with
             | Ok _filled ->
               orders_total := !orders_total + 1
             | Error e ->
               errors := e :: !errors);
            return ()))
    in
    state.cycle_count <- state.cycle_count + 1;
    return
      { orderbook_ok = !ob_ok
      ; signals_generated = !signals_total
      ; orders_placed = !orders_total
      ; errors = List.rev !errors
      }

  (** Main trading loop.
      Polls at [interval], calls [strategy] each cycle.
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

  (** Strategy-aware cycle: kill switch → fetch OBs → on_tick → risk check → execute → on_fill.

      Unlike [run_cycle] which takes a plain function, this integrates with the
      delta hedge strategy's stateful on_tick/on_fill interface and performs
      risk checks before each execution. *)
  let run_strategy_cycle
    state
    ~instruments
    ~(kill_switch : Sibyl_risk.Kill_switch.t)
    ~(risk_limits : Sibyl_risk.Greeks_risk.limits)
    ~(on_tick : orderbook -> Strategy_intf.signal list)
    ~(on_fill : fill -> unit)
    ~(portfolio_greeks : unit -> Sibyl_contract.Greeks.t)
    =
    (* Layer 1: kill switch *)
    match Sibyl_risk.Kill_switch.check kill_switch with
    | Error reason ->
      return
        { orderbook_ok = true
        ; signals_generated = 0
        ; orders_placed = 0
        ; errors = [ sprintf "KILLED: %s" reason ]
        }
    | Ok () ->
      let errors = ref [] in
      let signals_total = ref 0 in
      let orders_total = ref 0 in
      let ob_ok = ref true in
      let%bind () =
        Deferred.List.iter ~how:`Sequential instruments ~f:(fun inst ->
          let%bind ob_result = E.get_orderbook state.conn inst in
          match ob_result with
          | Error e ->
            ob_ok := false;
            errors := e :: !errors;
            return ()
          | Ok ob ->
            let signals = on_tick ob in
            signals_total := !signals_total + List.length signals;
            Deferred.List.iter ~how:`Sequential signals ~f:(fun (sig_ : Strategy_intf.signal) ->
              (* Risk check: would this signal's execution violate Greeks limits? *)
              let greeks = portfolio_greeks () in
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
                let%bind exec_result = execute_signal state
                  { instrument = sig_.instrument
                  ; side = sig_.side
                  ; price_cents = sig_.price_cents
                  ; quantity = sig_.quantity
                  ; reason = sig_.reason
                  }
                in
                (match exec_result with
                 | Ok filled ->
                   orders_total := !orders_total + 1;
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
                   on_fill fill;
                   return ()
                 | Error e ->
                   errors := e :: !errors;
                   return ())))
      in
      state.cycle_count <- state.cycle_count + 1;
      return
        { orderbook_ok = !ob_ok
        ; signals_generated = !signals_total
        ; orders_placed = !orders_total
        ; errors = List.rev !errors
        }

  (** Strategy-aware trading loop with kill switch, risk checks, and checkpointing.

      Mirrors Sibyl's LiveTrader.run() pattern. *)
  let run_with_strategy
    state
    ~instruments
    ~(kill_switch : Sibyl_risk.Kill_switch.t)
    ~(risk_limits : Sibyl_risk.Greeks_risk.limits)
    ~(on_tick : orderbook -> Strategy_intf.signal list)
    ~(on_fill : fill -> unit)
    ~(portfolio_greeks : unit -> Sibyl_contract.Greeks.t)
    ~interval
    ?(on_cycle = fun _result -> return ())
    ?(on_checkpoint = fun () -> return ())
    ()
    =
    Deferred.repeat_until_finished () (fun () ->
      if not state.running
      then return (`Finished ())
      else (
        let%bind result =
          run_strategy_cycle state ~instruments ~kill_switch ~risk_limits
            ~on_tick ~on_fill ~portfolio_greeks
        in
        let%bind () = on_cycle result in
        let%bind () = on_checkpoint () in
        let%bind () = after interval in
        return (`Repeat ())))
end
