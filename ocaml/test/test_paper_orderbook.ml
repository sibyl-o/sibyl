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

let make_order ~side ~price_cents =
  { id = ""; instrument = btc_perp; side; price_cents; quantity = 1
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
    let order = make_order ~side:Buy ~price_cents:9520_00 in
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
    let order = make_order ~side:Sell ~price_cents:9490_00 in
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
    let order = make_order ~side:Buy ~price_cents:9520_00 in
    let%bind place = Sibyl_exchange.Paper.place_order conn order in
    (match place with
     | Ok filled ->
       Alcotest.(check int) "fallback price" 9520_00 filled.price_cents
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
    ]
