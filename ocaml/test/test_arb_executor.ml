(** Tests for cross-exchange arb executor. *)

open! Core
open! Async
open Sibyl_contract.Instrument

let make_opp ?(net_arb = 5) ?(max_qty = 10) ?(direction = "buy_kalshi_sell_poly")
    pair_id =
  Sibyl_ipc.Message.
    { pair_id
    ; kalshi_ticker = sprintf "KXBTC-%s" pair_id
    ; polymarket_token_id = sprintf "poly-%s" pair_id
    ; kalshi_yes_bid = 55
    ; kalshi_yes_ask = 57
    ; poly_yes_bid = 48
    ; poly_yes_ask = 50
    ; direction
    ; gross_arb_cents = net_arb + 3
    ; net_arb_cents = net_arb
    ; max_quantity = max_qty
    }

let make_queue opps =
  Sibyl_ipc.Message.
    { opportunities = opps
    ; updated_at = "2026-03-08T12:00:00Z"
    ; scan_cycle = 1
    }

let config = Sibyl_trading.Arb_executor.
  { min_arb_cents = 2
  ; max_quantity_per_arb = 10
  ; timeout_s = 5.0
  ; max_concurrent_arbs = 3
  }

(* ── Filtering tests ────────────────────────── *)

let test_filter_by_min_arb () =
  let queue = make_queue [
    make_opp ~net_arb:5 "high";
    make_opp ~net_arb:1 "low";    (* below min_arb_cents=2 *)
    make_opp ~net_arb:3 "medium";
  ] in
  let filtered = Sibyl_trading.Arb_executor.filter_opportunities ~config queue in
  Alcotest.(check int) "filters below threshold" 2 (List.length filtered);
  (* Sorted by net_arb descending *)
  let first = List.hd_exn filtered in
  Alcotest.(check string) "highest first" "high" first.pair_id

let test_filter_max_concurrent () =
  let queue = make_queue [
    make_opp ~net_arb:10 "a";
    make_opp ~net_arb:8 "b";
    make_opp ~net_arb:6 "c";
    make_opp ~net_arb:4 "d";  (* exceeds max_concurrent=3 *)
    make_opp ~net_arb:2 "e";  (* exceeds max_concurrent=3 *)
  ] in
  let filtered = Sibyl_trading.Arb_executor.filter_opportunities ~config queue in
  Alcotest.(check int) "capped at max_concurrent" 3 (List.length filtered)

let test_filter_zero_quantity () =
  let queue = make_queue [
    make_opp ~net_arb:5 ~max_qty:0 "zero_qty";
    make_opp ~net_arb:5 ~max_qty:10 "good";
  ] in
  let filtered = Sibyl_trading.Arb_executor.filter_opportunities ~config queue in
  Alcotest.(check int) "filters zero quantity" 1 (List.length filtered);
  Alcotest.(check string) "keeps good" "good" (List.hd_exn filtered).pair_id

(* ── Order construction tests ───────────────── *)

let test_kalshi_order_buy_direction () =
  let opp = make_opp ~direction:"buy_kalshi_sell_poly" "test" in
  let order = Sibyl_trading.Arb_executor.kalshi_order_of_arb opp ~quantity:5 in
  Alcotest.(check bool) "side is Buy" true
    (equal_side order.side Buy);
  Alcotest.(check int) "price is ask" 57 order.price_cents;
  Alcotest.(check int) "quantity" 5 order.quantity

let test_kalshi_order_sell_direction () =
  let opp = make_opp ~direction:"sell_kalshi_buy_poly" "test" in
  let order = Sibyl_trading.Arb_executor.kalshi_order_of_arb opp ~quantity:3 in
  Alcotest.(check bool) "side is Sell" true
    (equal_side order.side Sell);
  Alcotest.(check int) "price is bid" 55 order.price_cents

let test_poly_order_buy_direction () =
  let opp = make_opp ~direction:"sell_kalshi_buy_poly" "test" in
  let order = Sibyl_trading.Arb_executor.poly_order_of_arb opp ~quantity:5 in
  Alcotest.(check bool) "side is Buy" true
    (equal_side order.side Buy);
  Alcotest.(check int) "price is ask" 50 order.price_cents

let test_poly_order_sell_direction () =
  let opp = make_opp ~direction:"buy_kalshi_sell_poly" "test" in
  let order = Sibyl_trading.Arb_executor.poly_order_of_arb opp ~quantity:3 in
  Alcotest.(check bool) "side is Sell" true
    (equal_side order.side Sell);
  Alcotest.(check int) "price is bid" 48 order.price_cents

(* ── Execute single tests ──────────────────── *)

let test_both_legs_filled () =
  Thread_safe.block_on_async_exn (fun () ->
    let opp = make_opp ~net_arb:5 "both-fill" in
    let make_fill (order : order) : (order, string) Result.t Deferred.t =
      return (Ok { order with id = "fill-" ^ order.id; status = Filled
                 ; filled_quantity = order.quantity })
    in
    let cancel_noop _id = return (Ok ()) in
    let%bind result =
      Sibyl_trading.Arb_executor.execute_single
        ~kalshi_place:make_fill ~poly_place:make_fill
        ~kalshi_cancel:cancel_noop ~poly_cancel:cancel_noop
        ~config opp
    in
    Alcotest.(check string) "pair_id" "both-fill" result.pair_id;
    (match result.status with
     | `Both_filled -> ()
     | _ -> Alcotest.fail "expected Both_filled");
    Alcotest.(check bool) "kalshi order present" true
      (Option.is_some result.kalshi_order_id);
    Alcotest.(check bool) "poly order present" true
      (Option.is_some result.poly_order_id);
    return ())

let test_kalshi_fails () =
  Thread_safe.block_on_async_exn (fun () ->
    let opp = make_opp ~net_arb:5 "k-fail" in
    let k_fail _order = return (Error "Kalshi rejected") in
    let p_fill (order : order) : (order, string) Result.t Deferred.t =
      return (Ok { order with id = "fill-p"; status = Filled
                 ; filled_quantity = order.quantity })
    in
    let cancel_noop _id = return (Ok ()) in
    let%bind result =
      Sibyl_trading.Arb_executor.execute_single
        ~kalshi_place:k_fail ~poly_place:p_fill
        ~kalshi_cancel:cancel_noop ~poly_cancel:cancel_noop
        ~config opp
    in
    (match result.status with
     | `Partial -> ()
     | _ -> Alcotest.fail "expected Partial");
    Alcotest.(check bool) "kalshi order absent" true
      (Option.is_none result.kalshi_order_id);
    Alcotest.(check bool) "poly order present" true
      (Option.is_some result.poly_order_id);
    return ())

let test_both_fail () =
  Thread_safe.block_on_async_exn (fun () ->
    let opp = make_opp ~net_arb:5 "both-fail" in
    let fail _order = return (Error "rejected") in
    let cancel_noop _id = return (Ok ()) in
    let%bind result =
      Sibyl_trading.Arb_executor.execute_single
        ~kalshi_place:fail ~poly_place:fail
        ~kalshi_cancel:cancel_noop ~poly_cancel:cancel_noop
        ~config opp
    in
    (match result.status with
     | `Failed -> ()
     | _ -> Alcotest.fail "expected Failed");
    Alcotest.(check int) "zero pnl" 0 result.net_pnl_cents;
    return ())

let test_filtered_zero_quantity () =
  Thread_safe.block_on_async_exn (fun () ->
    let opp = make_opp ~net_arb:5 ~max_qty:0 "zero" in
    let fail _order = return (Error "should not be called") in
    let cancel_noop _id = return (Ok ()) in
    let%bind result =
      Sibyl_trading.Arb_executor.execute_single
        ~kalshi_place:fail ~poly_place:fail
        ~kalshi_cancel:cancel_noop ~poly_cancel:cancel_noop
        ~config opp
    in
    (match result.status with
     | `Filtered -> ()
     | _ -> Alcotest.fail "expected Filtered");
    return ())

(* ── Test suite ─────────────────────────────── *)

let () =
  Alcotest.run "arb_executor" [
    "filter", [
      Alcotest.test_case "min_arb" `Quick test_filter_by_min_arb;
      Alcotest.test_case "max_concurrent" `Quick test_filter_max_concurrent;
      Alcotest.test_case "zero_quantity" `Quick test_filter_zero_quantity;
    ];
    "order_construction", [
      Alcotest.test_case "kalshi_buy" `Quick test_kalshi_order_buy_direction;
      Alcotest.test_case "kalshi_sell" `Quick test_kalshi_order_sell_direction;
      Alcotest.test_case "poly_buy" `Quick test_poly_order_buy_direction;
      Alcotest.test_case "poly_sell" `Quick test_poly_order_sell_direction;
    ];
    "execution", [
      Alcotest.test_case "both_filled" `Quick test_both_legs_filled;
      Alcotest.test_case "kalshi_fails" `Quick test_kalshi_fails;
      Alcotest.test_case "both_fail" `Quick test_both_fail;
      Alcotest.test_case "filtered_zero_qty" `Quick test_filtered_zero_quantity;
    ];
  ]
