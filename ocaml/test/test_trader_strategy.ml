(** Tests for trader loop with strategy integration (kill switch, risk checks). *)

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

(* ── Kill switch blocks everything ─────────── *)

let test_kill_switch_blocks () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    Sibyl_risk.Kill_switch.trip kill_switch ~reason:"test halt";
    let signals_called = ref false in
    let on_tick _ob =
      signals_called := true;
      [] in
    let on_fill _fill = () in
    let portfolio_greeks () = Sibyl_contract.Greeks.zero in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~kill_switch ~risk_limits
        ~on_tick ~on_fill ~portfolio_greeks ()
    in
    Alcotest.(check bool) "signals not called" false !signals_called;
    Alcotest.(check int) "1 error" 1 (List.length result.errors);
    Alcotest.(check bool) "contains KILLED" true
      (String.is_prefix (List.hd_exn result.errors) ~prefix:"KILLED");
    return ())

(* ── Risk violation blocks signal ──────────── *)

let test_risk_violation_blocks () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    (* Inject orderbook for the instrument *)
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    (* Set very tight delta limit that will be violated *)
    let risk_limits : Sibyl_risk.Greeks_risk.limits =
      { max_abs_delta = 0.001  (* impossibly tight *)
      ; max_abs_gamma = 50.0
      ; max_abs_vega = 10000.0
      ; max_concentration = 0.30
      }
    in
    let on_tick _ob =
      (* Generate a signal *)
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 1; reason = "test" }
      ] in
    let on_fill _fill = () in
    (* Report portfolio delta that exceeds the tight limit *)
    let portfolio_greeks () =
      Sibyl_contract.Greeks.{ delta = 50.0; gamma = 0.0; theta = 0.0
                            ; vega = 0.0; rho = 0.0 }
    in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~kill_switch ~risk_limits
        ~on_tick ~on_fill ~portfolio_greeks ()
    in
    Alcotest.(check int) "1 signal generated" 1 result.signals_generated;
    Alcotest.(check int) "0 orders placed" 0 result.orders_placed;
    Alcotest.(check bool) "has risk error" true
      (List.exists result.errors ~f:(fun e ->
         String.is_substring e ~substring:"risk violation"));
    return ())

(* ── Normal cycle: on_tick + on_fill called ── *)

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
    let on_tick _ob =
      tick_called := true;
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 1; reason = "test signal" }
      ] in
    let on_fill _fill = fill_called := true in
    let portfolio_greeks () = Sibyl_contract.Greeks.zero in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~kill_switch ~risk_limits
        ~on_tick ~on_fill ~portfolio_greeks ()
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
    let on_tick _ob = [] in
    let on_fill _fill = () in
    let portfolio_greeks () = Sibyl_contract.Greeks.zero in
    (* Run one cycle then stop *)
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
        ~instruments:[ btc_perp ] ~kill_switch ~risk_limits
        ~on_tick ~on_fill ~portfolio_greeks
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
    let on_tick _ob = [] in
    let on_fill _fill = () in
    let portfolio_greeks () = Sibyl_contract.Greeks.zero in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[] ~kill_switch ~risk_limits
        ~on_tick ~on_fill ~portfolio_greeks ()
    in
    Alcotest.(check int) "0 signals" 0 result.signals_generated;
    Alcotest.(check int) "0 orders" 0 result.orders_placed;
    Alcotest.(check int) "0 errors" 0 (List.length result.errors);
    return ())

(* ── Multiple instruments ──────────────────── *)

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
    let ticks = ref 0 in
    let on_tick _ob =
      ticks := !ticks + 1;
      [] in
    let on_fill _fill = () in
    let portfolio_greeks () = Sibyl_contract.Greeks.zero in
    let%bind _result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp; eth_perp ] ~kill_switch ~risk_limits
        ~on_tick ~on_fill ~portfolio_greeks ()
    in
    (* on_tick should be called once per instrument *)
    Alcotest.(check int) "2 ticks" 2 !ticks;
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
    let on_tick _ob =
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 2; reason = "test" }
      ] in
    let on_fill fill = received_fill := Some fill in
    let portfolio_greeks () = Sibyl_contract.Greeks.zero in
    let%bind _result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~kill_switch ~risk_limits
        ~on_tick ~on_fill ~portfolio_greeks ()
    in
    (match !received_fill with
     | Some fill ->
       Alcotest.(check bool) "buy side" true (equal_side fill.side Buy);
       Alcotest.(check int) "qty 2" 2 fill.quantity;
       Alcotest.(check bool) "has order_id" true
         (String.is_prefix fill.order_id ~prefix:"PAPER-")
     | None -> Alcotest.fail "no fill received");
    return ())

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
    ]
