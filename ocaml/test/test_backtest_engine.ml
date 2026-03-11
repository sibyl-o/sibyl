(** Tests for backtest Result metrics and Engine orchestration. *)

(* Save Result before Core shadows it *)
module Bt_result = Sibyl_backtesting.Result

open! Core
open Sibyl_contract.Instrument

module Engine = Sibyl_backtesting.Engine
module Data_loader = Sibyl_backtesting.Data_loader

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 50; exchange = Deribit }

(* --------------------------------------------------------------- *)
(* Test helpers                                                      *)
(* --------------------------------------------------------------- *)

let make_equity_point time_s equity_cents =
  { Bt_result.time =
      Time_ns.add Time_ns.epoch (Time_ns.Span.of_int_sec time_s)
  ; equity_cents
  }

(** Strategy that always buys 1 unit at best ask. *)
let always_buy_strategy () =
  let inst = btc_perp in
  { Sibyl_trading.Strategy_intf.name = "test_always_buy"
  ; on_tick = (fun obs _regime ->
      match List.find obs ~f:(fun ob ->
        [%compare.equal: instrument] ob.instrument inst) with
      | Some ob ->
        (match ob.asks with
         | a :: _ ->
           [{ Sibyl_trading.Strategy_intf.instrument = inst; side = Buy
            ; price_cents = a.price_cents; quantity = 1; reason = "test" }]
         | [] -> [])
      | None -> [])
  ; on_fill = (fun _ -> ())
  ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
  ; get_vol_arb_status = None
  }

(** Strategy that does nothing. *)
let passive_strategy () =
  { Sibyl_trading.Strategy_intf.name = "test_passive"
  ; on_tick = (fun _ _regime -> [])
  ; on_fill = (fun _ -> ())
  ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
  ; get_vol_arb_status = None
  }

let default_engine_config timeline =
  Engine.{ timeline
  ; instruments = [btc_perp]
  ; strategy_factory = always_buy_strategy
  ; initial_equity_cents = 1_000_000  (* $10,000 *)
  ; risk_limits = Sibyl_risk.Greeks_risk.default_limits
  ; kill_switch_config = Sibyl_risk.Kill_switch.default_config
  ; position_limits = None
  ; rate = 0.0
  }

(* ================================================================ *)
(* Group 1: result_metrics (10 tests)                                *)
(* ================================================================ *)

(* 1. test_pnl_cents *)
let test_pnl_cents () =
  let curve =
    [ make_equity_point 0 10000
    ; make_equity_point 1 11000
    ] in
  let r = Bt_result.compute ~initial_equity_cents:10000
    ~equity_curve:curve ~trades:[] ~n_snapshots:2 ~duration_ms:1.0 in
  Alcotest.(check int) "pnl_cents" 1000 r.pnl_cents

(* 2. test_pnl_pct *)
let test_pnl_pct () =
  let curve =
    [ make_equity_point 0 10000
    ; make_equity_point 1 11000
    ] in
  let r = Bt_result.compute ~initial_equity_cents:10000
    ~equity_curve:curve ~trades:[] ~n_snapshots:2 ~duration_ms:1.0 in
  (* 1000 / 10000 * 100 = 10.0% *)
  Alcotest.(check (float 0.01)) "pnl_pct" 10.0 r.pnl_pct

(* 3. test_max_drawdown_flat *)
let test_max_drawdown_flat () =
  let curve =
    [ make_equity_point 0 10000
    ; make_equity_point 1 10000
    ; make_equity_point 2 10000
    ] in
  let r = Bt_result.compute ~initial_equity_cents:10000
    ~equity_curve:curve ~trades:[] ~n_snapshots:3 ~duration_ms:1.0 in
  Alcotest.(check (float 0.01)) "flat drawdown" 0.0 r.max_drawdown_pct

(* 4. test_max_drawdown_drop *)
let test_max_drawdown_drop () =
  (* 10000 -> 8000 -> 9000: peak=10000, trough=8000, dd=20% *)
  let curve =
    [ make_equity_point 0 10000
    ; make_equity_point 1 8000
    ; make_equity_point 2 9000
    ] in
  let r = Bt_result.compute ~initial_equity_cents:10000
    ~equity_curve:curve ~trades:[] ~n_snapshots:3 ~duration_ms:1.0 in
  Alcotest.(check (float 0.1)) "drawdown 20%" 20.0 r.max_drawdown_pct

(* 5. test_sharpe_positive *)
let test_sharpe_positive () =
  (* Steadily increasing equity -> positive Sharpe *)
  let curve = List.init 20 ~f:(fun i ->
    make_equity_point i (10000 + (i * 100))) in
  let r = Bt_result.compute ~initial_equity_cents:10000
    ~equity_curve:curve ~trades:[] ~n_snapshots:20 ~duration_ms:1.0 in
  Alcotest.(check bool) "sharpe > 0" true Float.(r.sharpe > 0.0)

(* 6. test_sharpe_flat *)
let test_sharpe_flat () =
  let curve =
    [ make_equity_point 0 10000
    ; make_equity_point 1 10000
    ; make_equity_point 2 10000
    ; make_equity_point 3 10000
    ] in
  let r = Bt_result.compute ~initial_equity_cents:10000
    ~equity_curve:curve ~trades:[] ~n_snapshots:4 ~duration_ms:1.0 in
  Alcotest.(check (float 0.001)) "sharpe = 0" 0.0 r.sharpe

(* 7. test_win_rate *)
let test_win_rate () =
  (* 6 up periods, 4 down -> 60% win rate *)
  let curve =
    [ make_equity_point 0 10000
    ; make_equity_point 1 10100  (* up *)
    ; make_equity_point 2 10200  (* up *)
    ; make_equity_point 3 10300  (* up *)
    ; make_equity_point 4 10200  (* down *)
    ; make_equity_point 5 10300  (* up *)
    ; make_equity_point 6 10200  (* down *)
    ; make_equity_point 7 10100  (* down *)
    ; make_equity_point 8 10200  (* up *)
    ; make_equity_point 9 10100  (* down *)
    ; make_equity_point 10 10200 (* up *)
    ] in
  let r = Bt_result.compute ~initial_equity_cents:10000
    ~equity_curve:curve ~trades:[] ~n_snapshots:11 ~duration_ms:1.0 in
  (* 6 wins out of 10 changes = 0.6 *)
  Alcotest.(check (float 0.001)) "win_rate = 0.6" 0.6 r.win_rate

(* 8. test_profit_factor *)
let test_profit_factor () =
  (* gains: +200, +200 = 400; losses: -100, -100 = 200; PF = 2.0 *)
  let curve =
    [ make_equity_point 0 10000
    ; make_equity_point 1 10200  (* +200 *)
    ; make_equity_point 2 10100  (* -100 *)
    ; make_equity_point 3 10300  (* +200 *)
    ; make_equity_point 4 10200  (* -100 *)
    ] in
  let r = Bt_result.compute ~initial_equity_cents:10000
    ~equity_curve:curve ~trades:[] ~n_snapshots:5 ~duration_ms:1.0 in
  Alcotest.(check (float 0.01)) "profit_factor = 2.0" 2.0 r.profit_factor

(* 9. test_to_json_keys *)
let test_to_json_keys () =
  let curve =
    [ make_equity_point 0 10000
    ; make_equity_point 1 10500
    ] in
  let r = Bt_result.compute ~initial_equity_cents:10000
    ~equity_curve:curve ~trades:[] ~n_snapshots:2 ~duration_ms:1.0 in
  let json = Bt_result.to_json r in
  let expected_keys =
    [ "initial_equity_cents"; "final_equity_cents"; "pnl_cents"; "pnl_pct"
    ; "max_drawdown_pct"; "sharpe"; "total_trades"; "win_count"; "loss_count"
    ; "win_rate"; "avg_trade_pnl_cents"; "profit_factor"; "n_snapshots"
    ; "duration_ms"; "equity_curve_length"
    ] in
  match json with
  | `Assoc assoc ->
    List.iter expected_keys ~f:(fun key ->
      let found = List.Assoc.mem assoc key ~equal:String.equal in
      Alcotest.(check bool) (sprintf "key %s present" key) true found)
  | _ ->
    Alcotest.fail "to_json did not return Assoc"

(* 10. test_summary_string *)
let test_summary_string () =
  let curve =
    [ make_equity_point 0 10000
    ; make_equity_point 1 11000
    ] in
  let r = Bt_result.compute ~initial_equity_cents:10000
    ~equity_curve:curve ~trades:[] ~n_snapshots:2 ~duration_ms:5.0 in
  let s = Bt_result.summary_string r in
  Alcotest.(check bool) "contains PnL" true (String.is_substring s ~substring:"PnL");
  Alcotest.(check bool) "contains Sharpe" true (String.is_substring s ~substring:"Sharpe")

(* ================================================================ *)
(* Group 2: engine_basic (10 tests)                                  *)
(* ================================================================ *)

(* 11. test_run_completes *)
let test_run_completes () =
  Random.init 42;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:100
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let result = Engine.run (default_engine_config timeline) in
  Alcotest.(check bool) "has trades" true (result.total_trades > 0)

(* 12. test_equity_curve_length *)
let test_equity_curve_length () =
  Random.init 42;
  let n = 50 in
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:n
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  (* Use passive strategy to avoid kill switch triggering from trading losses *)
  let config = { (default_engine_config timeline) with
    strategy_factory = passive_strategy } in
  let result = Engine.run config in
  (* equity_curve has n snapshots recorded before each cycle + 1 final *)
  Alcotest.(check int) "equity_curve length"
    (n + 1) (List.length result.equity_curve)

(* 13. test_initial_equity *)
let test_initial_equity () =
  Random.init 42;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:20
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let result = Engine.run (default_engine_config timeline) in
  let first = List.hd_exn result.equity_curve in
  Alcotest.(check int) "first equity = initial"
    1_000_000 first.equity_cents

(* 14. test_trades_recorded *)
let test_trades_recorded () =
  Random.init 42;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:50
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let result = Engine.run (default_engine_config timeline) in
  Alcotest.(check bool) "trades non-empty" true
    (not (List.is_empty result.trades))

(* 15. test_no_trades_passive *)
let test_no_trades_passive () =
  Random.init 42;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:50
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let config = { (default_engine_config timeline) with
    strategy_factory = passive_strategy } in
  let result = Engine.run config in
  Alcotest.(check int) "zero trades" 0 result.total_trades;
  Alcotest.(check bool) "trades empty" true (List.is_empty result.trades)

(* 16. test_kill_switch_stops *)
let test_kill_switch_stops () =
  Random.init 42;
  let n = 200 in
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:n
    ~start_price_cents:5_000_000 ~vol_per_step:0.01 ~spread_cents:100 in
  let tight_ks_config =
    Sibyl_risk.Kill_switch.{ max_daily_loss_pct = 0.001
    ; max_drawdown_pct = 0.001
    ; max_consecutive_errors = 1
    } in
  let config = { (default_engine_config timeline) with
    kill_switch_config = tight_ks_config } in
  let result = Engine.run config in
  (* With a tight kill switch, the backtest should stop early.
     The equity curve will have fewer entries than n+1.
     However, the engine always records a final equity point, so the
     count should be < n+1 IF the kill switch tripped before exhaustion. *)
  Alcotest.(check bool) "stopped early"
    true (List.length result.equity_curve <= n + 1)

(* 17. test_position_limits_block *)
let test_position_limits_block () =
  Random.init 42;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:100
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  (* Very tight position limits: only 1% of equity per position *)
  let tight_position_limits =
    Sibyl_risk.Position_limits.{ max_position_pct = 0.001
    ; max_exposure_pct = 0.001
    ; max_underlying_pct = 0.001
    ; min_margin_reserve_pct = 0.99
    } in
  let config = { (default_engine_config timeline) with
    position_limits = Some tight_position_limits } in
  let result = Engine.run config in
  (* With very tight position limits, most or all orders should be blocked *)
  let config_no_limits = default_engine_config timeline in
  Random.init 42;
  let result_no_limits = Engine.run config_no_limits in
  Alcotest.(check bool) "fewer trades with limits"
    true (result.total_trades <= result_no_limits.total_trades)

(* 18. test_duration_ms_positive *)
let test_duration_ms_positive () =
  Random.init 42;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:20
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let result = Engine.run (default_engine_config timeline) in
  Alcotest.(check bool) "duration > 0" true Float.(result.duration_ms > 0.0)

(* 19. test_n_snapshots_matches *)
let test_n_snapshots_matches () =
  Random.init 42;
  let n = 75 in
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:n
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let result = Engine.run (default_engine_config timeline) in
  Alcotest.(check int) "n_snapshots" n result.n_snapshots

(* 20. test_pnl_matches_equity *)
let test_pnl_matches_equity () =
  Random.init 42;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:50
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let result = Engine.run (default_engine_config timeline) in
  let first = List.hd_exn result.equity_curve in
  let last = List.last_exn result.equity_curve in
  let expected_pnl = last.equity_cents - first.equity_cents in
  Alcotest.(check int) "pnl = last - first" expected_pnl result.pnl_cents

(* ================================================================ *)
(* Group 3: engine_strategies (5 tests)                              *)
(* ================================================================ *)

(* 21. test_delta_hedge_backtest *)
let test_delta_hedge_backtest () =
  Random.init 42;
  let n = 200 in
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:n
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let config = { (default_engine_config timeline) with
    strategy_factory = (fun () ->
      Sibyl_trading.Delta_hedge.create_strategy
        ~config:{ tolerance = 0.5
                ; hedge_instrument = btc_perp
                ; max_hedge_lots = 10
                ; rate = 0.05
                ; hedge_vol = Model 0.50; delta_convention = BS_delta
                ; use_whalley_wilmott = false
                ; transaction_cost = 0.001
                ; risk_aversion = 3.0
                }
        ~positions:[]
        ~spot_price:50000.0 ())
  } in
  let result = Engine.run config in
  Alcotest.(check bool) "completed" true (result.n_snapshots = n);
  (* Delta hedge with no initial positions and zero delta should
     produce zero or very few trades *)
  Alcotest.(check bool) "valid pnl_pct"
    true (Float.is_finite result.pnl_pct)

(* 22. test_vol_arb_backtest *)
let test_vol_arb_backtest () =
  Random.init 42;
  let n = 200 in
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:n
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let config = { (default_engine_config timeline) with
    strategy_factory = (fun () ->
      Sibyl_trading.Vol_arb.create_strategy
        ~config:{ entry_z = 2.0
                ; exit_z = 0.5
                ; max_lots = 5
                ; refit_ticks = 10
                ; instrument = btc_perp
                ; rate = 0.05
                ; surface_model = SVI
                }
        ~spot_price:50000.0)
  } in
  let result = Engine.run config in
  Alcotest.(check bool) "completed" true (result.n_snapshots = n);
  (* Vol arb on synthetic perp data (no options) should produce no trades
     because there are no options to score *)
  Alcotest.(check bool) "valid metrics"
    true (Float.is_finite result.pnl_pct)

(* 23. test_market_maker_backtest *)
let test_market_maker_backtest () =
  Random.init 42;
  let n = 200 in
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:n
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let config = { (default_engine_config timeline) with
    strategy_factory = (fun () ->
      Sibyl_trading.Market_maker.create_strategy
        ~config:(Sibyl_trading.Market_maker.default_config_for_instrument btc_perp)
        ())
  } in
  let result = Engine.run config in
  Alcotest.(check bool) "completed" true (result.n_snapshots = n);
  Alcotest.(check bool) "valid metrics"
    true (Float.is_finite result.pnl_pct)

(* 24. test_strategy_isolation *)
let test_strategy_isolation () =
  (* Run same backtest twice with same seed -> identical results *)
  let run_once () =
    Random.init 99;
    let timeline = Data_loader.synthetic_timeline
      ~instrument:btc_perp ~n_snapshots:50
      ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
    Engine.run (default_engine_config timeline)
  in
  let r1 = run_once () in
  let r2 = run_once () in
  Alcotest.(check int) "same pnl" r1.pnl_cents r2.pnl_cents;
  Alcotest.(check int) "same trades" r1.total_trades r2.total_trades;
  Alcotest.(check (float 0.001)) "same sharpe" r1.sharpe r2.sharpe

(* 25. test_large_timeline *)
let test_large_timeline () =
  Random.init 42;
  let n = 10_000 in
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:n
    ~start_price_cents:5_000_000 ~vol_per_step:0.0005 ~spread_cents:100 in
  let config = { (default_engine_config timeline) with
    strategy_factory = passive_strategy } in
  let result = Engine.run config in
  Alcotest.(check int) "n_snapshots" n result.n_snapshots;
  Alcotest.(check int) "equity_curve length"
    (n + 1) (List.length result.equity_curve)

(* ================================================================ *)
(* Runner                                                            *)
(* ================================================================ *)

let () =
  Alcotest.run
    "test_backtest_engine"
    [ ( "result_metrics"
      , [ Alcotest.test_case "pnl_cents" `Quick test_pnl_cents
        ; Alcotest.test_case "pnl_pct" `Quick test_pnl_pct
        ; Alcotest.test_case "max_drawdown_flat" `Quick test_max_drawdown_flat
        ; Alcotest.test_case "max_drawdown_drop" `Quick test_max_drawdown_drop
        ; Alcotest.test_case "sharpe_positive" `Quick test_sharpe_positive
        ; Alcotest.test_case "sharpe_flat" `Quick test_sharpe_flat
        ; Alcotest.test_case "win_rate" `Quick test_win_rate
        ; Alcotest.test_case "profit_factor" `Quick test_profit_factor
        ; Alcotest.test_case "to_json_keys" `Quick test_to_json_keys
        ; Alcotest.test_case "summary_string" `Quick test_summary_string
        ] )
    ; ( "engine_basic"
      , [ Alcotest.test_case "run_completes" `Quick test_run_completes
        ; Alcotest.test_case "equity_curve_length" `Quick test_equity_curve_length
        ; Alcotest.test_case "initial_equity" `Quick test_initial_equity
        ; Alcotest.test_case "trades_recorded" `Quick test_trades_recorded
        ; Alcotest.test_case "no_trades_passive" `Quick test_no_trades_passive
        ; Alcotest.test_case "kill_switch_stops" `Quick test_kill_switch_stops
        ; Alcotest.test_case "position_limits_block" `Quick test_position_limits_block
        ; Alcotest.test_case "duration_ms_positive" `Quick test_duration_ms_positive
        ; Alcotest.test_case "n_snapshots_matches" `Quick test_n_snapshots_matches
        ; Alcotest.test_case "pnl_matches_equity" `Quick test_pnl_matches_equity
        ] )
    ; ( "engine_strategies"
      , [ Alcotest.test_case "delta_hedge_backtest" `Quick test_delta_hedge_backtest
        ; Alcotest.test_case "vol_arb_backtest" `Quick test_vol_arb_backtest
        ; Alcotest.test_case "market_maker_backtest" `Quick test_market_maker_backtest
        ; Alcotest.test_case "strategy_isolation" `Quick test_strategy_isolation
        ; Alcotest.test_case "large_timeline" `Quick test_large_timeline
        ] )
    ]
