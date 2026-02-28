(** Tests for preflight smoke test — connectivity checks before trading loop. *)

open! Core
open! Async
open Sibyl_contract.Instrument

let run_async f = Thread_safe.block_on_async_exn f

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let eth_perp =
  Future
    { underlying = "ETH"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let sol_perp =
  Future
    { underlying = "SOL"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

module PaperTrader = Sibyl_trading.Trader.Make(Sibyl_exchange.Paper)

let make_ob inst =
  { instrument = inst
  ; bids = [ { price_cents = 9500_00; quantity = 100 } ]
  ; asks = [ { price_cents = 9510_00; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

(* Test 1: all_pass_paper — all checks pass on paper exchange *)
let test_all_pass_paper () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob btc_perp);
    let state = PaperTrader.create_state conn in
    let%bind pf = PaperTrader.run_preflight state ~instruments:[ btc_perp ] in
    Alcotest.(check bool) "all passed" true pf.all_passed;
    Alcotest.(check int) "3 checks" 3 (List.length pf.checks);
    return ())

(* Test 2: reports_latency — total latency > 0 *)
let test_reports_latency () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob btc_perp);
    let state = PaperTrader.create_state conn in
    let%bind pf = PaperTrader.run_preflight state ~instruments:[ btc_perp ] in
    Alcotest.(check bool) "total_latency >= 0" true
      Float.(pf.total_latency_ms >= 0.0);
    List.iter pf.checks ~f:(fun c ->
      Alcotest.(check bool) (sprintf "%s latency >= 0" c.name) true
        Float.(c.latency_ms >= 0.0));
    return ())

(* Test 3: check_names — meaningful name strings *)
let test_check_names () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob btc_perp);
    let state = PaperTrader.create_state conn in
    let%bind pf = PaperTrader.run_preflight state ~instruments:[ btc_perp ] in
    let names = List.map pf.checks ~f:(fun c -> c.name) in
    Alcotest.(check bool) "has balance" true
      (List.exists names ~f:(fun n -> String.is_substring n ~substring:"balance"));
    Alcotest.(check bool) "has orderbook" true
      (List.exists names ~f:(fun n -> String.is_substring n ~substring:"orderbook"));
    Alcotest.(check bool) "has positions" true
      (List.exists names ~f:(fun n -> String.is_substring n ~substring:"positions"));
    return ())

(* Test 4: multiple_instruments — 3 instruments → 3 orderbook checks + balance + positions *)
let test_multiple_instruments () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob btc_perp);
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob eth_perp);
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob sol_perp);
    let state = PaperTrader.create_state conn in
    let%bind pf = PaperTrader.run_preflight state
      ~instruments:[ btc_perp; eth_perp; sol_perp ] in
    (* 1 balance + 3 orderbook + 1 positions = 5 checks *)
    Alcotest.(check int) "5 checks" 5 (List.length pf.checks);
    Alcotest.(check bool) "all passed" true pf.all_passed;
    return ())

(* Test 5: result_summary — all_passed=true when all pass *)
let test_result_summary () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob btc_perp);
    let state = PaperTrader.create_state conn in
    let%bind pf = PaperTrader.run_preflight state ~instruments:[ btc_perp ] in
    (* Verify each individual check *)
    List.iter pf.checks ~f:(fun c ->
      Alcotest.(check bool) (sprintf "%s passed" c.name) true c.passed);
    Alcotest.(check bool) "all_passed consistent" true pf.all_passed;
    return ())

(* Test 6: preflight_blocks_start — failed preflight sets running=false *)
let test_preflight_blocks_start () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    (* Set balance to 0 to make preflight fail *)
    conn.balance <- { conn.balance with total_equity_cents = 0; available_cents = 0 };
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ _regime -> [])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    (* Set running state to track if the loop was entered *)
    let cycle_count = ref 0 in
    let%bind () = PaperTrader.run_with_strategy state
      ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
      ~interval:(Core.sec 60.0) ~preflight:true
      ~on_cycle:(fun _r -> cycle_count := !cycle_count + 1; return ())
      ()
    in
    Alcotest.(check bool) "running=false" false state.running;
    Alcotest.(check int) "0 cycles ran" 0 !cycle_count;
    return ())

let () =
  Alcotest.run
    "preflight"
    [ ( "checks"
      , [ Alcotest.test_case "all_pass" `Quick test_all_pass_paper
        ; Alcotest.test_case "latency" `Quick test_reports_latency
        ; Alcotest.test_case "names" `Quick test_check_names
        ; Alcotest.test_case "multi_instruments" `Quick test_multiple_instruments
        ; Alcotest.test_case "summary" `Quick test_result_summary
        ] )
    ; ( "wiring"
      , [ Alcotest.test_case "blocks_start" `Quick test_preflight_blocks_start
        ] )
    ]
