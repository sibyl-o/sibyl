(** Backtest engine — orchestrates strategy execution over historical data.

    Creates a Backtest EXCHANGE, runs the Trader functor against the timeline,
    collects equity curve and trade log, computes Result metrics.

    Architecture:
    1. Create a Backtest connection with the timeline
    2. Set it as the active connection via Backtest.set_active
    3. Instantiate the Trader functor with Backtest as the EXCHANGE
    4. Loop through the timeline:
       - Record equity point BEFORE each cycle
       - Advance the timeline cursor (updates orderbooks)
       - Run one strategy cycle through the full risk pipeline
       - Stop if kill switch trips or timeline exhausted
    5. Collect equity curve and trade log
    6. Compute result metrics via Result.compute

    Uses [Thread_safe.block_on_async_exn] to bridge sync→async. The Trader
    functor uses Async for exchange calls, but in backtest mode everything
    resolves immediately (no real I/O). *)

(* Save reference to our Result module before Core shadows it *)
module Bt_result = Result

open! Core
open! Async
open Sibyl_contract.Instrument

(* ----------------------------------------------------------------------- *)
(* Trader functor instantiation                                             *)
(* ----------------------------------------------------------------------- *)

module BT_trader = Sibyl_trading.Trader.Make (Sibyl_exchange.Backtest)

(* ----------------------------------------------------------------------- *)
(* Configuration                                                            *)
(* ----------------------------------------------------------------------- *)

type config =
  { timeline : Sibyl_exchange.Backtest.timeline
  ; instruments : instrument list
  ; strategy_factory : unit -> Sibyl_trading.Strategy_intf.strategy
  ; initial_equity_cents : int
  ; risk_limits : Sibyl_risk.Greeks_risk.limits
  ; kill_switch_config : Sibyl_risk.Kill_switch.config
  ; position_limits : Sibyl_risk.Position_limits.config option
  ; rate : float  (** Not used in backtest but kept for API consistency *)
  }

(* ----------------------------------------------------------------------- *)
(* Engine loop                                                              *)
(* ----------------------------------------------------------------------- *)

(** Run a complete backtest. Returns result metrics.

    Creates a Backtest exchange, runs the strategy through every snapshot
    in the timeline, and computes performance metrics from the equity
    curve and trade log. *)
let run (config : config) : Bt_result.t =
  let start_time = Time_ns.now () in
  (* 1. Create and activate the backtest connection *)
  let conn =
    Sibyl_exchange.Backtest.create_connection
      ~timeline:config.timeline
      ~initial_balance_cents:config.initial_equity_cents
      ()
  in
  Sibyl_exchange.Backtest.set_active conn;
  (* 2. Create strategy, risk infrastructure, and tracking *)
  let strategy = config.strategy_factory () in
  let kill_switch =
    Sibyl_risk.Kill_switch.create
      ~initial_equity_cents:config.initial_equity_cents
      ~config:config.kill_switch_config
      ()
  in
  let order_tracker = Sibyl_trading.Order_tracker.create () in
  let slippage = Sibyl_trading.Slippage.create () in
  let equity_curve = ref [] in
  (* 3. Run the backtest loop inside Async *)
  Thread_safe.block_on_async_exn (fun () ->
    (* Connect to the backtest exchange *)
    let%bind conn_result = Sibyl_exchange.Backtest.connect () in
    let bt_conn =
      match conn_result with
      | Ok c -> c
      | Error e -> failwith (sprintf "Backtest connect failed: %s" e)
    in
    let state = BT_trader.create_state bt_conn in
    (* Main loop: advance timeline, record equity, run strategy cycle *)
    let rec loop () =
      (* Stop conditions: timeline exhausted or kill switch tripped *)
      if Sibyl_exchange.Backtest.is_exhausted conn
      then return ()
      else if Sibyl_risk.Kill_switch.is_killed kill_switch
      then return ()
      else begin
        (* Record equity point BEFORE this cycle *)
        equity_curve :=
          { Bt_result.time = Sibyl_exchange.Backtest.current_time conn
          ; equity_cents = conn.balance.total_equity_cents
          }
          :: !equity_curve;
        (* Advance the timeline to get fresh orderbooks *)
        let _more = Sibyl_exchange.Backtest.advance conn in
        (* Update kill switch equity tracking *)
        let _event =
          Sibyl_risk.Kill_switch.update_equity kill_switch
            ~current_equity_cents:conn.balance.total_equity_cents
        in
        (* Run one strategy cycle through the full risk pipeline *)
        let%bind _result =
          BT_trader.run_strategy_cycle
            state
            ~instruments:config.instruments
            ~strategy
            ~kill_switch
            ~risk_limits:config.risk_limits
            ?position_limits:config.position_limits
            ~order_tracker
            ~slippage
            ()
        in
        loop ()
      end
    in
    loop ());
  (* 4. Record final equity point *)
  equity_curve :=
    { Bt_result.time = Sibyl_exchange.Backtest.current_time conn
    ; equity_cents = conn.balance.total_equity_cents
    }
    :: !equity_curve;
  (* 5. Compute timing *)
  let end_time = Time_ns.now () in
  let duration_ms = Time_ns.Span.to_ms (Time_ns.diff end_time start_time) in
  (* 6. Collect and format results *)
  let equity_curve = List.rev !equity_curve in
  let trades =
    List.rev_map
      (Sibyl_exchange.Backtest.trade_log conn)
      ~f:(fun (te : Sibyl_exchange.Backtest.trade_entry) ->
        { Bt_result.instrument = instrument_to_string te.instrument
        ; side = te.side
        ; price_cents = te.price_cents
        ; quantity = te.quantity
        ; at = te.at
        })
  in
  (* 7. Compute result metrics *)
  Bt_result.compute
    ~initial_equity_cents:config.initial_equity_cents
    ~equity_curve
    ~trades
    ~n_snapshots:(Array.length config.timeline)
    ~duration_ms

(* ----------------------------------------------------------------------- *)
(* Convenience: run with default risk config                                *)
(* ----------------------------------------------------------------------- *)

(** Run a backtest with sensible defaults for risk configuration.

    Uses the default kill switch config (10% daily loss, 20% drawdown,
    10 consecutive errors) and default Greeks limits. No position limits. *)
let run_simple
    ~(timeline : Sibyl_exchange.Backtest.timeline)
    ~(instruments : instrument list)
    ~(strategy_factory : unit -> Sibyl_trading.Strategy_intf.strategy)
    ~(initial_equity_cents : int)
    ()
  : Bt_result.t
  =
  run
    { timeline
    ; instruments
    ; strategy_factory
    ; initial_equity_cents
    ; risk_limits = Sibyl_risk.Greeks_risk.default_limits
    ; kill_switch_config = Sibyl_risk.Kill_switch.default_config
    ; position_limits = None
    ; rate = 0.0
    }

(* ----------------------------------------------------------------------- *)
(* Multi-run: parameter sweep                                               *)
(* ----------------------------------------------------------------------- *)

(** Run multiple backtests with different configurations.
    Returns a list of (label, result) pairs. Useful for parameter sweeps. *)
let run_multi (configs : (string * config) list) : (string * Bt_result.t) list =
  List.map configs ~f:(fun (label, cfg) ->
    let result = run cfg in
    (label, result))

(** Pretty-print a comparison table of multiple results. *)
let compare_results (results : (string * Bt_result.t) list) : string =
  let header =
    sprintf "%-20s %10s %8s %8s %8s %6s"
      "Label" "PnL($)" "PnL(%)" "Sharpe" "MaxDD%" "Trades"
  in
  let separator = String.make (String.length header) '-' in
  let rows =
    List.map results ~f:(fun (label, r) ->
      sprintf "%-20s %10.2f %7.1f%% %8.2f %7.1f%% %6d"
        (String.prefix label 20)
        (Float.of_int r.pnl_cents /. 100.0)
        r.pnl_pct
        r.sharpe
        r.max_drawdown_pct
        r.total_trades)
  in
  String.concat ~sep:"\n" (header :: separator :: rows)
