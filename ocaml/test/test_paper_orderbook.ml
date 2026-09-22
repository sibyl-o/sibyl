(** Tests for paper client orderbook injection and realistic fill pricing. *)

open! Core
open! Async
open Sibyl_contract.Instrument

let run_async f = Thread_safe.block_on_async_exn f

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let make_orderbook ~bids ~asks =
  { instrument = btc_perp; bids; asks; timestamp = Time_ns.now () }

let make_order ?(quantity = 1) ~side ~price_cents () =
  { id = ""; instrument = btc_perp; side; price_cents; quantity
  ; filled_quantity = 0; status = Pending; created_at = Time_ns.now () }

(* ── Orderbook injection ───────────────────── *)

let test_inject_orderbook () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let ob = make_orderbook
      ~bids:[ { price_cents = 9500_00; quantity = 10 } ]
      ~asks:[ { price_cents = 9510_00; quantity = 5 } ] in
    Sibyl_exchange.Paper.inject_orderbook conn ob;
    let%bind ob_result = Sibyl_exchange.Paper.get_orderbook conn btc_perp in
    (match ob_result with
     | Ok book ->
       Alcotest.(check int) "bids" 1 (List.length book.bids);
       Alcotest.(check int) "asks" 1 (List.length book.asks);
       let bid = List.hd_exn book.bids in
       Alcotest.(check int) "bid price" 9500_00 bid.price_cents
     | Error e -> Alcotest.fail e);
    return ())

let test_get_orderbook_returns_injected () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let ob = make_orderbook
      ~bids:[ { price_cents = 100_00; quantity = 1 } ]
      ~asks:[ { price_cents = 101_00; quantity = 1 } ] in
    Sibyl_exchange.Paper.inject_orderbook conn ob;
    let%bind ob2 = Sibyl_exchange.Paper.get_orderbook conn btc_perp in
    (match ob2 with
     | Ok book ->
       let ask = List.hd_exn book.asks in
       Alcotest.(check int) "ask price" 101_00 ask.price_cents
     | Error e -> Alcotest.fail e);
    return ())

let test_empty_fallback () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let eth_perp = Future
      { underlying = "ETH"; expiry = Perpetual
      ; multiplier = 1; tick_size_cents = 1; exchange = Deribit } in
    let%bind ob = Sibyl_exchange.Paper.get_orderbook conn eth_perp in
    (match ob with
     | Ok book ->
       Alcotest.(check int) "empty bids" 0 (List.length book.bids);
       Alcotest.(check int) "empty asks" 0 (List.length book.asks)
     | Error e -> Alcotest.fail e);
    return ())

let test_fill_at_best_ask () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let ob = make_orderbook
      ~bids:[ { price_cents = 9500_00; quantity = 10 } ]
      ~asks:[ { price_cents = 9510_00; quantity = 5 } ] in
    Sibyl_exchange.Paper.inject_orderbook conn ob;
    let order = make_order ~side:Buy ~price_cents:9520_00 () in
    let%bind place = Sibyl_exchange.Paper.place_order conn order in
    (match place with
     | Ok filled ->
       (* Buy should fill at best ask (9510_00), not order price *)
       Alcotest.(check int) "fill at ask" 9510_00 filled.price_cents
     | Error e -> Alcotest.fail e);
    return ())

let test_fill_at_best_bid () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let ob = make_orderbook
      ~bids:[ { price_cents = 9500_00; quantity = 10 } ]
      ~asks:[ { price_cents = 9510_00; quantity = 5 } ] in
    Sibyl_exchange.Paper.inject_orderbook conn ob;
    let order = make_order ~side:Sell ~price_cents:9490_00 () in
    let%bind place = Sibyl_exchange.Paper.place_order conn order in
    (match place with
     | Ok filled ->
       (* Sell should fill at best bid (9500_00), not order price *)
       Alcotest.(check int) "fill at bid" 9500_00 filled.price_cents
     | Error e -> Alcotest.fail e);
    return ())

let test_fill_fallback_no_ob () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    (* No orderbook injected — falls back to order price *)
    let order = make_order ~side:Buy ~price_cents:9520_00 () in
    let%bind place = Sibyl_exchange.Paper.place_order conn order in
    (match place with
     | Ok filled ->
       Alcotest.(check int) "fallback price" 9520_00 filled.price_cents
     | Error e -> Alcotest.fail e);
    return ())

(* ── Mark-to-market tests ────────────────────── *)

let test_mtm_updates_unrealized () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    (* Buy at 50_00, then inject OB showing mid at 55_00 *)
    let ob1 = make_orderbook
      ~bids:[ { price_cents = 50_00; quantity = 10 } ]
      ~asks:[ { price_cents = 50_00; quantity = 10 } ] in
    Sibyl_exchange.Paper.inject_orderbook conn ob1;
    let order = make_order ~side:Buy ~price_cents:50_00 () in
    let%bind _ = Sibyl_exchange.Paper.place_order conn order in
    (* Inject new OB with higher price *)
    let ob2 = make_orderbook
      ~bids:[ { price_cents = 53_00; quantity = 10 } ]
      ~asks:[ { price_cents = 57_00; quantity = 10 } ] in
    Sibyl_exchange.Paper.inject_orderbook conn ob2;
    Sibyl_exchange.Paper.update_unrealized_pnl conn;
    let%bind pos_result = Sibyl_exchange.Paper.get_positions conn in
    (match pos_result with
     | Ok positions ->
       let pos = List.hd_exn positions in
       (* mid = (53_00 + 57_00) / 2 = 55_00, unrealized = (55_00 - 50_00) * 1 = 5_00 *)
       Alcotest.(check int) "unrealized pnl" 5_00 pos.unrealized_pnl_cents
     | Error e -> Alcotest.fail e);
    return ())

let test_balance_decrements_on_buy () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let initial_balance = conn.balance.available_cents in
    let order = make_order ~quantity:2 ~side:Buy ~price_cents:100_00 () in
    let%bind _ = Sibyl_exchange.Paper.place_order conn order in
    (* Balance should decrease by price * quantity = 100_00 * 2 = 200_00 *)
    let expected = initial_balance - 200_00 in
    Alcotest.(check int) "available after buy" expected conn.balance.available_cents;
    return ())

let test_balance_increments_on_sell () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let initial_balance = conn.balance.available_cents in
    let order = make_order ~quantity:3 ~side:Sell ~price_cents:100_00 () in
    let%bind _ = Sibyl_exchange.Paper.place_order conn order in
    (* Balance should increase by price * quantity = 100_00 * 3 = 300_00 *)
    let expected = initial_balance + 300_00 in
    Alcotest.(check int) "available after sell" expected conn.balance.available_cents;
    return ())

let test_equity_reflects_unrealized () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let ob = make_orderbook
      ~bids:[ { price_cents = 50_00; quantity = 10 } ]
      ~asks:[ { price_cents = 50_00; quantity = 10 } ] in
    Sibyl_exchange.Paper.inject_orderbook conn ob;
    let order = make_order ~quantity:2 ~side:Buy ~price_cents:50_00 () in
    let%bind _ = Sibyl_exchange.Paper.place_order conn order in
    (* Inject higher price *)
    let ob2 = make_orderbook
      ~bids:[ { price_cents = 60_00; quantity = 10 } ]
      ~asks:[ { price_cents = 60_00; quantity = 10 } ] in
    Sibyl_exchange.Paper.inject_orderbook conn ob2;
    Sibyl_exchange.Paper.update_unrealized_pnl conn;
    let%bind bal = Sibyl_exchange.Paper.get_balance conn in
    (match bal with
     | Ok b ->
       (* Cash paid for the two shares; NAV adds their full current mark. *)
       let expected_equity = b.available_cents + 2 * 60_00 in
       Alcotest.(check int) "equity = cash + marked positions"
         expected_equity b.total_equity_cents
     | Error e -> Alcotest.fail e);
    return ())

let test_avg_price_weighted () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    (* Buy 2 @ 50_00 *)
    let order1 = make_order ~quantity:2 ~side:Buy ~price_cents:50_00 () in
    let%bind _ = Sibyl_exchange.Paper.place_order conn order1 in
    (* Buy 3 @ 60_00 — inject OB so fill is at 60_00 *)
    let ob = make_orderbook
      ~bids:[ { price_cents = 58_00; quantity = 10 } ]
      ~asks:[ { price_cents = 60_00; quantity = 10 } ] in
    Sibyl_exchange.Paper.inject_orderbook conn ob;
    let order2 = make_order ~quantity:3 ~side:Buy ~price_cents:60_00 () in
    let%bind _ = Sibyl_exchange.Paper.place_order conn order2 in
    let%bind pos_result = Sibyl_exchange.Paper.get_positions conn in
    (match pos_result with
     | Ok positions ->
       let pos = List.hd_exn positions in
       (* weighted avg = (50_00 * 2 + 60_00 * 3) / 5 = 280_00 / 5 = 56_00 *)
       Alcotest.(check int) "quantity" 5 pos.quantity;
       Alcotest.(check int) "weighted avg" 56_00 pos.avg_price_cents
     | Error e -> Alcotest.fail e);
    return ())

let test_avg_price_stable_on_reduce () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    (* Buy 5 @ 50_00 *)
    let order1 = make_order ~quantity:5 ~side:Buy ~price_cents:50_00 () in
    let%bind _ = Sibyl_exchange.Paper.place_order conn order1 in
    (* Sell 2 @ 60_00 (reducing position) — inject OB so fill is at 60_00 *)
    let ob = make_orderbook
      ~bids:[ { price_cents = 60_00; quantity = 10 } ]
      ~asks:[ { price_cents = 62_00; quantity = 10 } ] in
    Sibyl_exchange.Paper.inject_orderbook conn ob;
    let order2 = make_order ~quantity:2 ~side:Sell ~price_cents:60_00 () in
    let%bind _ = Sibyl_exchange.Paper.place_order conn order2 in
    let%bind pos_result = Sibyl_exchange.Paper.get_positions conn in
    (match pos_result with
     | Ok positions ->
       let pos = List.hd_exn positions in
       (* avg should stay 50_00 — reducing doesn't change cost basis *)
       Alcotest.(check int) "quantity after reduce" 3 pos.quantity;
       Alcotest.(check int) "avg stable on reduce" 50_00 pos.avg_price_cents
     | Error e -> Alcotest.fail e);
    return ())

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "paper_orderbook"
    [ ( "injection"
      , [ Alcotest.test_case "inject" `Quick test_inject_orderbook
        ; Alcotest.test_case "get_returns_injected" `Quick test_get_orderbook_returns_injected
        ; Alcotest.test_case "empty_fallback" `Quick test_empty_fallback
        ] )
    ; ( "fills"
      , [ Alcotest.test_case "buy_at_best_ask" `Quick test_fill_at_best_ask
        ; Alcotest.test_case "sell_at_best_bid" `Quick test_fill_at_best_bid
        ; Alcotest.test_case "fallback_no_ob" `Quick test_fill_fallback_no_ob
        ] )
    ; ( "mark_to_market"
      , [ Alcotest.test_case "mtm_updates_unrealized" `Quick test_mtm_updates_unrealized
        ; Alcotest.test_case "balance_decrements_on_buy" `Quick test_balance_decrements_on_buy
        ; Alcotest.test_case "balance_increments_on_sell" `Quick test_balance_increments_on_sell
        ; Alcotest.test_case "equity_reflects_unrealized" `Quick test_equity_reflects_unrealized
        ; Alcotest.test_case "avg_price_weighted" `Quick test_avg_price_weighted
        ; Alcotest.test_case "avg_price_stable_on_reduce" `Quick test_avg_price_stable_on_reduce
        ] )
    ]
