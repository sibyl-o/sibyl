(** Tests for backtest exchange, data loader, and functor integration. *)

open! Core
open! Async
open Sibyl_contract.Instrument

let run_async f = Thread_safe.block_on_async_exn f

(** [ok_or_fail] extracts Ok from a string-error result, or fails the test. *)
let ok_or_fail = function
  | Ok v -> v
  | Error e -> failwith e

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 50; exchange = Deribit }

(* -- Test helpers -------------------------------------------------- *)

module BT = Sibyl_exchange.Backtest

let make_snapshot time_offset_s mid_cents inst =
  let time = Time_ns.add Time_ns.epoch
    (Time_ns.Span.of_int_sec time_offset_s) in
  let spread = 100 in  (* $1 spread in cents *)
  let bids = [{ price_cents = mid_cents - spread / 2; quantity = 10 }] in
  let asks = [{ price_cents = mid_cents + spread / 2; quantity = 10 }] in
  let ob = { instrument = inst; bids; asks; timestamp = time } in
  BT.{ time; orderbooks = [ob]; spot_price = Float.of_int mid_cents /. 100.0 }

let simple_timeline inst =
  [| make_snapshot 1 500000 inst   (* $5000 *)
   ; make_snapshot 2 500100 inst   (* $5001 *)
   ; make_snapshot 3 500200 inst   (* $5002 *)
   ; make_snapshot 4 500300 inst   (* $5003 *)
   ; make_snapshot 5 500400 inst   (* $5004 *)
  |]

(* ================================================================== *)
(* Group 1: backtest_exchange (12 tests)                               *)
(* ================================================================== *)

(* 1. test_create_connection *)
let test_create_connection () =
  let tl = simple_timeline btc_perp in
  let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
  Alcotest.(check int) "cursor starts at 0" 0 conn.cursor;
  Alcotest.(check int) "balance correct" 1_000_000 conn.balance.available_cents;
  Alcotest.(check int) "no trade log" 0 (List.length conn.trade_log)

(* 2. test_advance_cursor *)
let test_advance_cursor () =
  let tl = simple_timeline btc_perp in
  let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
  let ok = BT.advance conn in
  Alcotest.(check bool) "advance returns true" true ok;
  Alcotest.(check int) "cursor at 1" 1 conn.cursor

(* 3. test_advance_exhausted *)
let test_advance_exhausted () =
  let tl = simple_timeline btc_perp in
  let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
  (* Advance past all 5 snapshots *)
  for _ = 1 to 5 do ignore (BT.advance conn : bool) done;
  let ok = BT.advance conn in
  Alcotest.(check bool) "advance past end returns false" false ok

(* 4. test_is_exhausted_false *)
let test_is_exhausted_false () =
  let tl = simple_timeline btc_perp in
  let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
  Alcotest.(check bool) "fresh conn not exhausted" false (BT.is_exhausted conn)

(* 5. test_is_exhausted_true *)
let test_is_exhausted_true () =
  let tl = simple_timeline btc_perp in
  let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
  for _ = 1 to 5 do ignore (BT.advance conn : bool) done;
  Alcotest.(check bool) "exhausted after all" true (BT.is_exhausted conn)

(* 6. test_current_time *)
let test_current_time () =
  let tl = simple_timeline btc_perp in
  let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
  ignore (BT.advance conn : bool);
  let expected = Time_ns.add Time_ns.epoch (Time_ns.Span.of_int_sec 1) in
  Alcotest.(check bool) "time matches snapshot 0" true
    (Time_ns.equal (BT.current_time conn) expected)

(* 7. test_spot_price *)
let test_spot_price () =
  let tl = simple_timeline btc_perp in
  let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
  ignore (BT.advance conn : bool);
  let sp = BT.spot_price conn in
  (* mid_cents = 500000, so spot_price = 5000.0 *)
  Alcotest.(check (float 0.01)) "spot price matches" 5000.0 sp

(* 8. test_get_orderbook *)
let test_get_orderbook () =
  run_async (fun () ->
    let tl = simple_timeline btc_perp in
    let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
    ignore (BT.advance conn : bool);
    let%bind result = BT.get_orderbook conn btc_perp in
    let ob = ok_or_fail result in
    Alcotest.(check int) "1 bid" 1 (List.length ob.bids);
    Alcotest.(check int) "1 ask" 1 (List.length ob.asks);
    let bid = List.hd_exn ob.bids in
    let ask = List.hd_exn ob.asks in
    Alcotest.(check int) "bid = mid - 50" (500000 - 50) bid.price_cents;
    Alcotest.(check int) "ask = mid + 50" (500000 + 50) ask.price_cents;
    return ())

(* 9. test_place_order_buy *)
let test_place_order_buy () =
  run_async (fun () ->
    let tl = simple_timeline btc_perp in
    let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
    ignore (BT.advance conn : bool);
    let order =
      { id = ""; instrument = btc_perp; side = Buy; price_cents = 500050
      ; quantity = 1; filled_quantity = 0; status = Pending
      ; created_at = Time_ns.now () }
    in
    let%bind result = BT.place_order conn order in
    let filled = ok_or_fail result in
    Alcotest.(check bool) "filled status" true (equal_order_status filled.status Filled);
    (* Buy fills at best ask = mid + 50 = 500050 *)
    Alcotest.(check int) "filled at best ask" 500050 filled.price_cents;
    Alcotest.(check int) "filled quantity" 1 filled.filled_quantity;
    (* Check position updated *)
    let%bind pos_result = BT.get_positions conn in
    let positions = ok_or_fail pos_result in
    Alcotest.(check int) "1 position" 1 (List.length positions);
    let pos = List.hd_exn positions in
    Alcotest.(check int) "pos quantity = 1" 1 pos.quantity;
    return ())

(* 10. test_place_order_sell *)
let test_place_order_sell () =
  run_async (fun () ->
    let tl = simple_timeline btc_perp in
    let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
    ignore (BT.advance conn : bool);
    let order =
      { id = ""; instrument = btc_perp; side = Sell; price_cents = 499950
      ; quantity = 1; filled_quantity = 0; status = Pending
      ; created_at = Time_ns.now () }
    in
    let%bind result = BT.place_order conn order in
    let filled = ok_or_fail result in
    (* Sell fills at best bid = mid - 50 = 499950 *)
    Alcotest.(check int) "filled at best bid" 499950 filled.price_cents;
    (* Check position: short = -1 *)
    let%bind pos_result = BT.get_positions conn in
    let positions = ok_or_fail pos_result in
    let pos = List.hd_exn positions in
    Alcotest.(check int) "pos quantity = -1" (-1) pos.quantity;
    return ())

(* 11. test_get_balance *)
let test_get_balance () =
  run_async (fun () ->
    let tl = simple_timeline btc_perp in
    let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
    let%bind result = BT.get_balance conn in
    let bal = ok_or_fail result in
    Alcotest.(check int) "available" 1_000_000 bal.available_cents;
    Alcotest.(check int) "total equity" 1_000_000 bal.total_equity_cents;
    return ())

(* 12. test_trade_log *)
let test_trade_log () =
  run_async (fun () ->
    let tl = simple_timeline btc_perp in
    let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:10_000_000 () in
    ignore (BT.advance conn : bool);
    let order =
      { id = ""; instrument = btc_perp; side = Buy; price_cents = 500050
      ; quantity = 2; filled_quantity = 0; status = Pending
      ; created_at = Time_ns.now () }
    in
    let%bind _result = BT.place_order conn order in
    let log = BT.trade_log conn in
    Alcotest.(check int) "1 trade entry" 1 (List.length log);
    let entry = List.hd_exn log in
    Alcotest.(check bool) "buy side" true (equal_side entry.side Buy);
    Alcotest.(check int) "qty 2" 2 entry.quantity;
    Alcotest.(check int) "price at ask" 500050 entry.price_cents;
    return ())

(* ================================================================== *)
(* Group 2: data_loader (8 tests)                                      *)
(* ================================================================== *)

module DL = Sibyl_backtesting.Data_loader

(* 13. test_synthetic_count *)
let test_synthetic_count () =
  let tl = DL.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:20
    ~start_price_cents:500000 ~vol_per_step:0.001
    ~spread_cents:100 in
  Alcotest.(check int) "20 snapshots" 20 (Array.length tl)

(* 14. test_synthetic_start_price *)
let test_synthetic_start_price () =
  let tl = DL.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:5
    ~start_price_cents:500000 ~vol_per_step:0.0
    ~spread_cents:100 in
  let snap = tl.(0) in
  let ob = List.hd_exn snap.orderbooks in
  let mid = match mid_price_cents ob with Some m -> m | None -> 0 in
  Alcotest.(check int) "first mid = start_price" 500000 mid

(* 15. test_synthetic_has_bids_asks *)
let test_synthetic_has_bids_asks () =
  let tl = DL.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:10
    ~start_price_cents:500000 ~vol_per_step:0.01
    ~spread_cents:100 in
  Array.iter tl ~f:(fun snap ->
    List.iter snap.orderbooks ~f:(fun ob ->
      Alcotest.(check bool) "has bids" true (not (List.is_empty ob.bids));
      Alcotest.(check bool) "has asks" true (not (List.is_empty ob.asks))))

(* 16. test_synthetic_spread *)
let test_synthetic_spread () =
  (* With zero vol, all snapshots have the exact same price *)
  let tl = DL.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:5
    ~start_price_cents:500000 ~vol_per_step:0.0
    ~spread_cents:100 in
  Array.iter tl ~f:(fun snap ->
    let ob = List.hd_exn snap.orderbooks in
    let best_ask = (List.hd_exn ob.asks).price_cents in
    let best_bid = (List.hd_exn ob.bids).price_cents in
    let actual_spread = best_ask - best_bid in
    Alcotest.(check int) "spread = spread_cents" 100 actual_spread)

(* 17. test_synthetic_timestamps *)
let test_synthetic_timestamps () =
  let tl = DL.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:5
    ~start_price_cents:500000 ~vol_per_step:0.001
    ~spread_cents:100 in
  for i = 1 to Array.length tl - 1 do
    let prev = tl.(i - 1).time in
    let curr = tl.(i).time in
    let diff = Time_ns.diff curr prev in
    let diff_ns = Time_ns.Span.to_int_ns diff in
    Alcotest.(check int) "1s apart" 1_000_000_000 diff_ns
  done

(* 18. test_synthetic_spot_price *)
let test_synthetic_spot_price () =
  let tl = DL.synthetic_timeline
    ~instrument:btc_perp ~n_snapshots:5
    ~start_price_cents:500000 ~vol_per_step:0.0
    ~spread_cents:100 in
  Array.iter tl ~f:(fun snap ->
    let ob = List.hd_exn snap.orderbooks in
    let mid = match mid_price_cents ob with Some m -> m | None -> 0 in
    let expected_spot = Float.of_int mid /. 100.0 in
    Alcotest.(check (float 0.01)) "spot matches mid" expected_spot snap.spot_price)

(* 19. test_load_json_valid *)
let test_load_json_valid () =
  let json = {|[
    {"time_ns": 1000000000, "spot_price": 50000.0,
     "orderbooks": [
       {"instrument": "BTC-PERP",
        "bids": [[4999950, 10]], "asks": [[5000050, 10]]}
     ]}
  ]|} in
  let path = Filename_unix.temp_file "backtest" ".json" in
  Out_channel.write_all path ~data:json;
  let result = DL.load_json path in
  Alcotest.(check bool) "load succeeds" true (Result.is_ok result);
  let tl = ok_or_fail result in
  Alcotest.(check int) "1 snapshot" 1 (Array.length tl);
  let snap = tl.(0) in
  Alcotest.(check (float 0.01)) "spot_price" 50000.0 snap.spot_price;
  Alcotest.(check int) "1 orderbook" 1 (List.length snap.orderbooks);
  Core_unix.unlink path

(* 20. test_load_json_missing_file *)
let test_load_json_missing_file () =
  let result = DL.load_json "/tmp/nonexistent_backtest_file_12345.json" in
  Alcotest.(check bool) "missing file returns Error" true (Result.is_error result)

(* ================================================================== *)
(* Group 3: functor_integration (5 tests)                              *)
(* ================================================================== *)

module BT_trader = Sibyl_trading.Trader.Make(BT)

let always_buy_strategy inst =
  Sibyl_trading.Strategy_intf.
    { name = "test_always_buy"
    ; on_tick = (fun obs _regime ->
        match List.find obs ~f:(fun ob ->
          [%compare.equal: instrument] ob.instrument inst) with
        | Some ob ->
          (match ob.asks with
           | a :: _ ->
             [{ instrument = inst; side = Buy
              ; price_cents = a.price_cents; quantity = 1; reason = "test" }]
           | [] -> [])
        | None -> [])
    ; on_fill = (fun _ -> ())
    ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
    ; get_vol_arb_status = None
    }

let setup_backtest_conn () =
  let tl = simple_timeline btc_perp in
  let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:10_000_000 () in
  (* Advance once so orderbook is populated *)
  ignore (BT.advance conn : bool);
  BT.set_active conn;
  conn

(* 21. test_trader_functor_creates *)
let test_trader_functor_creates () =
  run_async (fun () ->
    let _conn = setup_backtest_conn () in
    let%bind result = BT.connect () in
    let conn = ok_or_fail result in
    let state = BT_trader.create_state conn in
    Alcotest.(check int) "cycle_count 0" 0 state.cycle_count;
    Alcotest.(check bool) "running" true state.running;
    return ())

(* 22. test_run_cycle_through *)
let test_run_cycle_through () =
  run_async (fun () ->
    let _conn = setup_backtest_conn () in
    let%bind result = BT.connect () in
    let conn = ok_or_fail result in
    let state = BT_trader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = always_buy_strategy btc_perp in
    let%bind cycle_result =
      BT_trader.run_strategy_cycle state
        ~instruments:[btc_perp] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check int) "1 signal" 1 cycle_result.signals_generated;
    Alcotest.(check int) "1 order" 1 cycle_result.orders_placed;
    Alcotest.(check int) "0 errors" 0 (List.length cycle_result.errors);
    return ())

(* 23. test_strategy_gets_orderbook *)
let test_strategy_gets_orderbook () =
  run_async (fun () ->
    let _conn = setup_backtest_conn () in
    let%bind result = BT.connect () in
    let conn = ok_or_fail result in
    let state = BT_trader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let received_obs = ref [] in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test_observer"
      ; on_tick = (fun obs _regime ->
          received_obs := obs;
          [])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let%bind _result =
      BT_trader.run_strategy_cycle state
        ~instruments:[btc_perp] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check int) "received 1 OB" 1 (List.length !received_obs);
    let ob = List.hd_exn !received_obs in
    (* After advancing once, bids should be at mid - 50 = 499950 *)
    let bid = List.hd_exn ob.bids in
    Alcotest.(check int) "bid price" 499950 bid.price_cents;
    return ())

(* 24. test_fill_updates_position *)
let test_fill_updates_position () =
  run_async (fun () ->
    let _conn = setup_backtest_conn () in
    let%bind result = BT.connect () in
    let conn = ok_or_fail result in
    let state = BT_trader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = always_buy_strategy btc_perp in
    let%bind _result =
      BT_trader.run_strategy_cycle state
        ~instruments:[btc_perp] ~strategy ~kill_switch ~risk_limits ()
    in
    let%bind pos_result = BT.get_positions conn in
    let positions = ok_or_fail pos_result in
    Alcotest.(check int) "1 position" 1 (List.length positions);
    let pos = List.hd_exn positions in
    Alcotest.(check int) "qty = 1" 1 pos.quantity;
    return ())

(* 25. test_remaining_count *)
let test_remaining_count () =
  let tl = simple_timeline btc_perp in
  let conn = BT.create_connection ~timeline:tl ~initial_balance_cents:1_000_000 () in
  Alcotest.(check int) "5 remaining initially" 5 (BT.remaining conn);
  ignore (BT.advance conn : bool);
  Alcotest.(check int) "4 remaining after 1 advance" 4 (BT.remaining conn);
  ignore (BT.advance conn : bool);
  ignore (BT.advance conn : bool);
  Alcotest.(check int) "2 remaining after 3 advances" 2 (BT.remaining conn);
  for _ = 1 to 2 do ignore (BT.advance conn : bool) done;
  Alcotest.(check int) "0 remaining when exhausted" 0 (BT.remaining conn)

(* ================================================================== *)
(* Runner                                                              *)
(* ================================================================== *)

let () =
  Alcotest.run
    "test_backtest_exchange"
    [ ( "backtest_exchange"
      , [ Alcotest.test_case "create_connection" `Quick test_create_connection
        ; Alcotest.test_case "advance_cursor" `Quick test_advance_cursor
        ; Alcotest.test_case "advance_exhausted" `Quick test_advance_exhausted
        ; Alcotest.test_case "is_exhausted_false" `Quick test_is_exhausted_false
        ; Alcotest.test_case "is_exhausted_true" `Quick test_is_exhausted_true
        ; Alcotest.test_case "current_time" `Quick test_current_time
        ; Alcotest.test_case "spot_price" `Quick test_spot_price
        ; Alcotest.test_case "get_orderbook" `Quick test_get_orderbook
        ; Alcotest.test_case "place_order_buy" `Quick test_place_order_buy
        ; Alcotest.test_case "place_order_sell" `Quick test_place_order_sell
        ; Alcotest.test_case "get_balance" `Quick test_get_balance
        ; Alcotest.test_case "trade_log" `Quick test_trade_log
        ] )
    ; ( "data_loader"
      , [ Alcotest.test_case "synthetic_count" `Quick test_synthetic_count
        ; Alcotest.test_case "synthetic_start_price" `Quick test_synthetic_start_price
        ; Alcotest.test_case "synthetic_has_bids_asks" `Quick test_synthetic_has_bids_asks
        ; Alcotest.test_case "synthetic_spread" `Quick test_synthetic_spread
        ; Alcotest.test_case "synthetic_timestamps" `Quick test_synthetic_timestamps
        ; Alcotest.test_case "synthetic_spot_price" `Quick test_synthetic_spot_price
        ; Alcotest.test_case "load_json_valid" `Quick test_load_json_valid
        ; Alcotest.test_case "load_json_missing_file" `Quick test_load_json_missing_file
        ] )
    ; ( "functor_integration"
      , [ Alcotest.test_case "trader_functor_creates" `Quick test_trader_functor_creates
        ; Alcotest.test_case "run_cycle_through" `Quick test_run_cycle_through
        ; Alcotest.test_case "strategy_gets_orderbook" `Quick test_strategy_gets_orderbook
        ; Alcotest.test_case "fill_updates_position" `Quick test_fill_updates_position
        ; Alcotest.test_case "remaining_count" `Quick test_remaining_count
        ] )
    ]
