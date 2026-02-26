(** Tests for Paper client after async migration.
    Verifies all EXCHANGE operations return correct Deferred results. *)

open! Core
open! Async
open Sibyl_contract.Instrument

let run_async f = Thread_safe.block_on_async_exn f

(* ── Connection ──────────────────────────────── *)

let test_connect () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    Alcotest.(check bool) "connect succeeds" true (Result.is_ok result);
    return ())

let test_connect_default_balance () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    match result with
    | Error _ -> Alcotest.fail "connect failed"
    | Ok conn ->
      let%bind bal = Sibyl_exchange.Paper.get_balance conn in
      (match bal with
       | Ok b ->
         Alcotest.(check int) "default balance" 10_000_00 b.available_cents;
         Alcotest.(check int) "default equity" 10_000_00 b.total_equity_cents
       | Error e -> Alcotest.fail e);
      return ())

(* ── Order placement ─────────────────────────── *)

let make_order () =
  { id = ""
  ; instrument =
      Future
        { underlying = "BTC"
        ; expiry = Perpetual
        ; multiplier = 1
        ; tick_size_cents = 1
        ; exchange = Deribit
        }
  ; side = Buy
  ; price_cents = 9500_00
  ; quantity = 1
  ; filled_quantity = 0
  ; status = Pending
  ; created_at = Time_ns.now ()
  }

let test_place_order () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let order = make_order () in
    let%bind place_result = Sibyl_exchange.Paper.place_order conn order in
    (match place_result with
     | Ok filled ->
       Alcotest.(check bool) "has id" true (String.is_prefix filled.id ~prefix:"PAPER-");
       Alcotest.(check bool) "filled" true (equal_order_status filled.status Filled);
       Alcotest.(check int) "filled qty" 1 filled.filled_quantity
     | Error e -> Alcotest.fail e);
    return ())

let test_place_creates_position () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let order = make_order () in
    let%bind _ = Sibyl_exchange.Paper.place_order conn order in
    let%bind pos_result = Sibyl_exchange.Paper.get_positions conn in
    (match pos_result with
     | Ok positions ->
       Alcotest.(check int) "one position" 1 (List.length positions);
       let pos = List.hd_exn positions in
       Alcotest.(check int) "qty" 1 pos.quantity
     | Error e -> Alcotest.fail e);
    return ())

let test_sell_reduces_position () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let buy = make_order () in
    let%bind _ = Sibyl_exchange.Paper.place_order conn buy in
    let sell = { buy with side = Sell } in
    let%bind _ = Sibyl_exchange.Paper.place_order conn sell in
    let%bind pos_result = Sibyl_exchange.Paper.get_positions conn in
    (match pos_result with
     | Ok positions ->
       let pos = List.hd_exn positions in
       Alcotest.(check int) "net zero" 0 pos.quantity
     | Error e -> Alcotest.fail e);
    return ())

(* ── Cancel ──────────────────────────────────── *)

let test_cancel_order () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let order = make_order () in
    let%bind place = Sibyl_exchange.Paper.place_order conn order in
    let filled = Result.ok_exn place in
    let%bind cancel = Sibyl_exchange.Paper.cancel_order conn filled.id in
    Alcotest.(check bool) "cancel ok" true (Result.is_ok cancel);
    return ())

let test_cancel_nonexistent () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let%bind cancel = Sibyl_exchange.Paper.cancel_order conn "FAKE-999" in
    Alcotest.(check bool) "cancel fails" true (Result.is_error cancel);
    return ())

(* ── Orderbook ───────────────────────────────── *)

let test_get_orderbook () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let inst = Future
      { underlying = "BTC"; expiry = Perpetual; multiplier = 1
      ; tick_size_cents = 1; exchange = Deribit } in
    let%bind ob = Sibyl_exchange.Paper.get_orderbook conn inst in
    (match ob with
     | Ok book ->
       Alcotest.(check int) "empty bids" 0 (List.length book.bids);
       Alcotest.(check int) "empty asks" 0 (List.length book.asks)
     | Error e -> Alcotest.fail e);
    return ())

(* ── Disconnect ──────────────────────────────── *)

let test_disconnect () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let%bind () = Sibyl_exchange.Paper.disconnect conn in
    Alcotest.(check pass) "disconnect ok" () ();
    return ())

(* ── Multiple orders ─────────────────────────── *)

let test_sequential_ids () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let o1 = make_order () in
    let o2 = make_order () in
    let%bind r1 = Sibyl_exchange.Paper.place_order conn o1 in
    let%bind r2 = Sibyl_exchange.Paper.place_order conn o2 in
    let f1 = Result.ok_exn r1 in
    let f2 = Result.ok_exn r2 in
    Alcotest.(check string) "first id" "PAPER-1" f1.id;
    Alcotest.(check string) "second id" "PAPER-2" f2.id;
    return ())

(* ── Runner ──────────────────────────────────── *)

let () =
  Alcotest.run
    "paper_async"
    [ ( "connection"
      , [ Alcotest.test_case "connect" `Quick test_connect
        ; Alcotest.test_case "default_balance" `Quick test_connect_default_balance
        ; Alcotest.test_case "disconnect" `Quick test_disconnect
        ] )
    ; ( "orders"
      , [ Alcotest.test_case "place" `Quick test_place_order
        ; Alcotest.test_case "position" `Quick test_place_creates_position
        ; Alcotest.test_case "sell_reduces" `Quick test_sell_reduces_position
        ; Alcotest.test_case "cancel" `Quick test_cancel_order
        ; Alcotest.test_case "cancel_nonexistent" `Quick test_cancel_nonexistent
        ; Alcotest.test_case "sequential_ids" `Quick test_sequential_ids
        ] )
    ; ( "orderbook"
      , [ Alcotest.test_case "get" `Quick test_get_orderbook
        ] )
    ]
