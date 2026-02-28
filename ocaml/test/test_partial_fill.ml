(** Tests for partial fill support in paper exchange and trader loop. *)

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

let make_order () : order =
  { id = ""; instrument = btc_perp; side = Buy
  ; price_cents = 9510_00; quantity = 10; filled_quantity = 0
  ; status = Pending; created_at = Time_ns.now () }

(* Test 1: full_fill_default — default pct=1.0, Filled status *)
let test_full_fill_default () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let%bind res = Sibyl_exchange.Paper.place_order conn (make_order ()) in
    let filled = Result.ok_exn res in
    Alcotest.(check int) "filled qty" 10 filled.filled_quantity;
    Alcotest.(check bool) "status Filled" true
      (equal_order_status filled.status Filled);
    return ())

(* Test 2: half_fill — 50% fill *)
let test_half_fill () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    Sibyl_exchange.Paper.set_partial_fill_pct conn 0.5;
    let%bind res = Sibyl_exchange.Paper.place_order conn (make_order ()) in
    let filled = Result.ok_exn res in
    Alcotest.(check int) "filled qty" 5 filled.filled_quantity;
    Alcotest.(check bool) "status Partially_filled" true
      (equal_order_status filled.status Partially_filled);
    return ())

(* Test 3: partial_position_update — position reflects only filled qty *)
let test_partial_position_update () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    Sibyl_exchange.Paper.set_partial_fill_pct conn 0.5;
    let%bind _res = Sibyl_exchange.Paper.place_order conn (make_order ()) in
    let%bind pos_res = Sibyl_exchange.Paper.get_positions conn in
    let positions = Result.ok_exn pos_res in
    let pos = List.hd_exn positions in
    Alcotest.(check int) "position qty" 5 pos.quantity;
    return ())

(* Test 4: min_fill_one — very small pct still fills at least 1 *)
let test_min_fill_one () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    Sibyl_exchange.Paper.set_partial_fill_pct conn 0.01;
    let order = { (make_order ()) with quantity = 1 } in
    let%bind res = Sibyl_exchange.Paper.place_order conn order in
    let filled = Result.ok_exn res in
    Alcotest.(check int) "min fill" 1 filled.filled_quantity;
    return ())

(* Test 5: partial_fill_logged — trader logs unfilled remainder *)
let test_partial_fill_logged () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    Sibyl_exchange.Paper.set_partial_fill_pct conn 0.5;
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ _regime ->
          [ { instrument = btc_perp; side = Buy; price_cents = 9510_00
            ; quantity = 10; reason = "test" } ])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check int) "1 order placed" 1 result.orders_placed;
    Alcotest.(check bool) "has partial fill error" true
      (List.exists result.errors ~f:(fun e ->
         String.is_substring e ~substring:"partial fill"));
    return ())

(* Test 6: partial_fill_callback — strategy.on_fill receives actual filled qty *)
let test_partial_fill_callback () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    Sibyl_exchange.Paper.set_partial_fill_pct conn 0.5;
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let fill_qty = ref 0 in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ _regime ->
          [ { instrument = btc_perp; side = Buy; price_cents = 9510_00
            ; quantity = 10; reason = "test" } ])
      ; on_fill = (fun (f : fill) -> fill_qty := f.quantity)
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let%bind _result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check int) "callback gets 5" 5 !fill_qty;
    return ())

let () =
  Alcotest.run
    "partial_fill"
    [ ( "paper"
      , [ Alcotest.test_case "full_default" `Quick test_full_fill_default
        ; Alcotest.test_case "half_fill" `Quick test_half_fill
        ; Alcotest.test_case "position_update" `Quick test_partial_position_update
        ; Alcotest.test_case "min_one" `Quick test_min_fill_one
        ] )
    ; ( "trader"
      , [ Alcotest.test_case "logged" `Quick test_partial_fill_logged
        ; Alcotest.test_case "callback" `Quick test_partial_fill_callback
        ] )
    ]
