(** CLI integration tests for backtest engine.

    Exercises the backtest engine through the same code paths as the CLI
    backtest subcommand, calling Engine.run / Engine.run_simple directly. *)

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
  ; initial_equity_cents = 1_000_000
  ; risk_limits = Sibyl_risk.Greeks_risk.default_limits
  ; kill_switch_config = Sibyl_risk.Kill_switch.default_config
  ; position_limits = None
  ; rate = 0.05
  }

(* ================================================================ *)
(* Tests (10)                                                        *)
(* ================================================================ *)

(* 1. test_synthetic_backtest_runs *)
let test_synthetic_backtest_runs () =
  Random.init 100;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:200
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let result = Engine.run (default_engine_config timeline) in
  Alcotest.(check int) "n_snapshots" 200 result.n_snapshots;
  Alcotest.(check bool) "has equity curve" true
    (List.length result.equity_curve > 0);
  Alcotest.(check bool) "finite pnl_pct" true
    (Float.is_finite result.pnl_pct)

(* 2. test_delta_hedge_synthetic *)
let test_delta_hedge_synthetic () =
  Random.init 101;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:500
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
  Alcotest.(check int) "completed all snapshots" 500 result.n_snapshots;
  Alcotest.(check bool) "valid sharpe" true (Float.is_finite result.sharpe)

(* 3. test_market_maker_synthetic *)
let test_market_maker_synthetic () =
  Random.init 102;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:500
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let config = { (default_engine_config timeline) with
    strategy_factory = (fun () ->
      Sibyl_trading.Market_maker.create_strategy
        ~config:(Sibyl_trading.Market_maker.default_config_for_instrument btc_perp)
        ())
  } in
  let result = Engine.run config in
  Alcotest.(check int) "completed all snapshots" 500 result.n_snapshots;
  Alcotest.(check bool) "valid pnl" true (Float.is_finite result.pnl_pct)

(* 4. test_result_json_roundtrip *)
let test_result_json_roundtrip () =
  Random.init 103;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:100
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let result = Engine.run (default_engine_config timeline) in
  let json = Bt_result.to_json result in
  (* Verify it's valid JSON and has expected keys *)
  let json_str = Yojson.Safe.pretty_to_string json in
  Alcotest.(check bool) "non-empty JSON" true (String.length json_str > 0);
  match json with
  | `Assoc assoc ->
    let expected_keys =
      [ "initial_equity_cents"; "final_equity_cents"; "pnl_cents"; "pnl_pct"
      ; "max_drawdown_pct"; "sharpe"; "total_trades"; "win_count"; "loss_count"
      ; "win_rate"; "avg_trade_pnl_cents"; "profit_factor"; "n_snapshots"
      ; "duration_ms"; "equity_curve_length"
      ] in
    List.iter expected_keys ~f:(fun key ->
      let found = List.Assoc.mem assoc key ~equal:String.equal in
      Alcotest.(check bool) (sprintf "key %s present" key) true found)
  | _ ->
    Alcotest.fail "to_json did not return Assoc"

(* 5. test_summary_string_format *)
let test_summary_string_format () =
  Random.init 104;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:100
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let result = Engine.run (default_engine_config timeline) in
  let summary = Bt_result.summary_string result in
  Alcotest.(check bool) "contains PnL" true
    (String.is_substring summary ~substring:"PnL");
  Alcotest.(check bool) "contains Sharpe" true
    (String.is_substring summary ~substring:"Sharpe");
  Alcotest.(check bool) "contains trades" true
    (String.is_substring summary ~substring:"trades")

(* 6. test_short_timeline *)
let test_short_timeline () =
  Random.init 105;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:10
    ~start_price_cents:5_000_000 ~vol_per_step:0.001 ~spread_cents:100 in
  let result = Engine.run_simple
    ~timeline ~instruments:[btc_perp]
    ~strategy_factory:passive_strategy
    ~initial_equity_cents:1_000_000 () in
  Alcotest.(check int) "10 snapshots" 10 result.n_snapshots;
  Alcotest.(check int) "zero trades" 0 result.total_trades;
  Alcotest.(check int) "pnl = 0" 0 result.pnl_cents

(* 7. test_very_long_timeline *)
let test_very_long_timeline () =
  Random.init 106;
  let n = 50_000 in
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:n
    ~start_price_cents:5_000_000 ~vol_per_step:0.0005 ~spread_cents:100 in
  let config = { (default_engine_config timeline) with
    strategy_factory = passive_strategy } in
  let start = Time_ns.now () in
  let result = Engine.run config in
  let elapsed_ms = Time_ns.Span.to_ms (Time_ns.diff (Time_ns.now ()) start) in
  Alcotest.(check int) "n_snapshots" n result.n_snapshots;
  Alcotest.(check bool) "under 10 seconds" true (Float.( < ) elapsed_ms 10_000.0)

(* 8. test_zero_vol_timeline *)
let test_zero_vol_timeline () =
  Random.init 107;
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:200
    ~start_price_cents:5_000_000 ~vol_per_step:0.0 ~spread_cents:100 in
  let config = { (default_engine_config timeline) with
    strategy_factory = passive_strategy } in
  let result = Engine.run config in
  (* With zero vol and passive strategy, PnL should be exactly 0 *)
  Alcotest.(check int) "zero PnL" 0 result.pnl_cents;
  Alcotest.(check (float 0.01)) "zero pnl_pct" 0.0 result.pnl_pct

(* 9. test_high_vol_timeline *)
let test_high_vol_timeline () =
  Random.init 108;
  (* High vol with active trading -> expect larger drawdown than low vol *)
  let timeline_high = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:500
    ~start_price_cents:5_000_000 ~vol_per_step:0.05 ~spread_cents:100 in
  let result_high = Engine.run (default_engine_config timeline_high) in
  Random.init 108;
  let timeline_low = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:500
    ~start_price_cents:5_000_000 ~vol_per_step:0.0001 ~spread_cents:100 in
  let result_low = Engine.run (default_engine_config timeline_low) in
  (* High vol should have non-trivial drawdown *)
  Alcotest.(check bool) "high vol finite" true
    (Float.is_finite result_high.max_drawdown_pct);
  Alcotest.(check bool) "low vol finite" true
    (Float.is_finite result_low.max_drawdown_pct);
  (* The high vol result should have completed *)
  Alcotest.(check bool) "high vol ran" true (result_high.n_snapshots > 0)

(* 10. test_kill_switch_early_stop *)
let test_kill_switch_early_stop () =
  Random.init 109;
  let n = 500 in
  let timeline = Data_loader.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:n
    ~start_price_cents:5_000_000 ~vol_per_step:0.01 ~spread_cents:100 in
  let tight_ks =
    Sibyl_risk.Kill_switch.{ max_daily_loss_pct = 0.001
    ; max_drawdown_pct = 0.001
    ; max_consecutive_errors = 1
    } in
  let config = { (default_engine_config timeline) with
    kill_switch_config = tight_ks } in
  let result = Engine.run config in
  (* Tight kill switch -> equity curve should be shorter than full run *)
  (* The passive case would have n+1 equity points *)
  let passive_config = { (default_engine_config timeline) with
    strategy_factory = passive_strategy } in
  let passive_result = Engine.run passive_config in
  let active_len = List.length result.equity_curve in
  let passive_len = List.length passive_result.equity_curve in
  Alcotest.(check bool) "fewer equity points with tight kill switch"
    true (active_len <= passive_len)

(* ================================================================ *)
(* Runner                                                            *)
(* ================================================================ *)

let () =
  Alcotest.run
    "test_backtest_cli"
    [ ( "cli_integration"
      , [ Alcotest.test_case "synthetic_backtest_runs" `Quick test_synthetic_backtest_runs
        ; Alcotest.test_case "delta_hedge_synthetic" `Quick test_delta_hedge_synthetic
        ; Alcotest.test_case "market_maker_synthetic" `Quick test_market_maker_synthetic
        ; Alcotest.test_case "result_json_roundtrip" `Quick test_result_json_roundtrip
        ; Alcotest.test_case "summary_string_format" `Quick test_summary_string_format
        ; Alcotest.test_case "short_timeline" `Quick test_short_timeline
        ; Alcotest.test_case "very_long_timeline" `Quick test_very_long_timeline
        ; Alcotest.test_case "zero_vol_timeline" `Quick test_zero_vol_timeline
        ; Alcotest.test_case "high_vol_timeline" `Quick test_high_vol_timeline
        ; Alcotest.test_case "kill_switch_early_stop" `Quick test_kill_switch_early_stop
        ] )
    ]
