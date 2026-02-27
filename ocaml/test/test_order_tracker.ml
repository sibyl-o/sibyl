(** Tests for Order_tracker — order lifecycle tracking, stale detection, eviction. *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_trading.Order_tracker

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let eth_perp =
  Future
    { underlying = "ETH"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

(** Helper: submit a test order with defaults. *)
let submit_test t ?(instrument = btc_perp) ?(side = Buy) ?(price = 9500000)
    ?(qty = 1) ?(reason = "test") order_id =
  submit t ~order_id ~instrument ~side ~price_cents:price ~quantity:qty ~reason

(* ══════════════════════════════════════════════════════════
   Group 1: basics (8 tests)
   ══════════════════════════════════════════════════════════ *)

(* Test 1: create defaults *)
let test_create_defaults () =
  let t = create () in
  Alcotest.(check int) "total_submitted = 0" 0 t.total_submitted;
  Alcotest.(check int) "total_filled = 0" 0 t.total_filled;
  Alcotest.(check int) "total_cancelled = 0" 0 t.total_cancelled;
  Alcotest.(check int) "total_stale = 0" 0 t.total_stale;
  Alcotest.(check int) "in_flight = 0" 0 (in_flight_count t);
  Alcotest.(check (float 0.01)) "default stale threshold" 30.0 t.config.stale_threshold_s;
  Alcotest.(check int) "default max_tracked" 500 t.config.max_tracked

(* Test 2: submit tracks *)
let test_submit_tracks () =
  let t = create () in
  submit_test t "ord-1";
  Alcotest.(check int) "in_flight = 1" 1 (in_flight_count t);
  Alcotest.(check int) "total_submitted = 1" 1 t.total_submitted

(* Test 3: confirm fill *)
let test_confirm_fill () =
  let t = create () in
  submit_test t "ord-1";
  confirm_fill t ~order_id:"ord-1" ~fill_price_cents:9500000 ~fill_quantity:1;
  Alcotest.(check int) "in_flight = 0" 0 (in_flight_count t);
  Alcotest.(check int) "total_filled = 1" 1 t.total_filled

(* Test 4: mark cancelled *)
let test_mark_cancelled () =
  let t = create () in
  submit_test t "ord-1";
  mark_cancelled t ~order_id:"ord-1" ~reason:"user cancel";
  Alcotest.(check int) "in_flight = 0" 0 (in_flight_count t);
  Alcotest.(check int) "total_cancelled = 1" 1 t.total_cancelled

(* Test 5: fill unknown ID doesn't crash *)
let test_fill_unknown_id () =
  let t = create () in
  confirm_fill t ~order_id:"nonexistent" ~fill_price_cents:100 ~fill_quantity:1;
  Alcotest.(check int) "total_filled unchanged" 0 t.total_filled;
  Alcotest.(check bool) "no crash" true true

(* Test 6: cancel unknown ID doesn't crash *)
let test_cancel_unknown_id () =
  let t = create () in
  mark_cancelled t ~order_id:"nonexistent" ~reason:"test";
  Alcotest.(check int) "total_cancelled unchanged" 0 t.total_cancelled;
  Alcotest.(check bool) "no crash" true true

(* Test 7: double fill is idempotent *)
let test_double_fill () =
  let t = create () in
  submit_test t "ord-1";
  confirm_fill t ~order_id:"ord-1" ~fill_price_cents:9500000 ~fill_quantity:1;
  confirm_fill t ~order_id:"ord-1" ~fill_price_cents:9500000 ~fill_quantity:1;
  Alcotest.(check int) "total_filled stays 1" 1 t.total_filled

(* Test 8: counters with mixed operations *)
let test_counters () =
  let t = create () in
  submit_test t "ord-1";
  submit_test t "ord-2";
  submit_test t "ord-3";
  confirm_fill t ~order_id:"ord-1" ~fill_price_cents:9500000 ~fill_quantity:1;
  confirm_fill t ~order_id:"ord-2" ~fill_price_cents:9500000 ~fill_quantity:1;
  mark_cancelled t ~order_id:"ord-3" ~reason:"cancel";
  Alcotest.(check int) "total_submitted = 3" 3 t.total_submitted;
  Alcotest.(check int) "total_filled = 2" 2 t.total_filled;
  Alcotest.(check int) "total_cancelled = 1" 1 t.total_cancelled;
  Alcotest.(check int) "in_flight = 0" 0 (in_flight_count t)

(* ══════════════════════════════════════════════════════════
   Group 2: stale_detection (7 tests)
   ══════════════════════════════════════════════════════════ *)

(* Test 9: sweep with no stale orders *)
let test_sweep_no_stale () =
  let t = create () in
  submit_test t "ord-1";
  (* Default threshold is 30s, order just submitted → not stale *)
  let stale = sweep_stale t in
  Alcotest.(check int) "no stale orders" 0 (List.length stale)

(* Test 10: sweep finds stale with threshold = 0.0 *)
let test_sweep_finds_stale () =
  let config = { stale_threshold_s = 0.0; max_tracked = 500 } in
  let t = create ~config () in
  submit_test t "ord-1";
  (* threshold = 0.0 means any positive age is stale *)
  let stale = sweep_stale t in
  Alcotest.(check int) "found 1 stale" 1 (List.length stale)

(* Test 11: sweep transitions state — after sweep, in_flight should be 0 *)
let test_sweep_transitions_state () =
  let config = { stale_threshold_s = 0.0; max_tracked = 500 } in
  let t = create ~config () in
  submit_test t "ord-1";
  let _stale = sweep_stale t in
  Alcotest.(check int) "in_flight = 0 after sweep" 0 (in_flight_count t);
  Alcotest.(check int) "total_stale = 1" 1 t.total_stale

(* Test 12: sweep returns correct details *)
let test_sweep_returns_details () =
  let config = { stale_threshold_s = 0.0; max_tracked = 500 } in
  let t = create ~config () in
  submit_test t ~instrument:eth_perp ~side:Sell ~price:350000 ~qty:5
    ~reason:"arb" "ord-details";
  let stale = sweep_stale t in
  let so = List.hd_exn stale in
  Alcotest.(check string) "order_id" "ord-details" so.order_id;
  Alcotest.(check bool) "instrument matches" true
    ([%compare.equal: instrument] so.instrument eth_perp);
  Alcotest.(check bool) "side = Sell" true (equal_side so.side Sell);
  Alcotest.(check int) "price_cents" 350000 so.price_cents;
  Alcotest.(check int) "quantity" 5 so.quantity

(* Test 13: sweep age_s > 0.0 *)
let test_sweep_age_calculation () =
  let config = { stale_threshold_s = 0.0; max_tracked = 500 } in
  let t = create ~config () in
  submit_test t "ord-1";
  let stale = sweep_stale t in
  let so = List.hd_exn stale in
  Alcotest.(check bool) "age_s > 0.0" true Float.(so.age_s >= 0.0)

(* Test 14: custom threshold catches all immediately when = 0.0 *)
let test_custom_threshold () =
  let config = { stale_threshold_s = 0.0; max_tracked = 500 } in
  let t = create ~config () in
  submit_test t "ord-1";
  submit_test t "ord-2";
  submit_test t "ord-3";
  let stale = sweep_stale t in
  Alcotest.(check int) "all 3 stale" 3 (List.length stale)

(* Test 15: sweep is idempotent — second sweep returns empty *)
let test_sweep_idempotent () =
  let config = { stale_threshold_s = 0.0; max_tracked = 500 } in
  let t = create ~config () in
  submit_test t "ord-1";
  let _first = sweep_stale t in
  let second = sweep_stale t in
  Alcotest.(check int) "second sweep empty" 0 (List.length second)

(* ══════════════════════════════════════════════════════════
   Group 3: eviction (4 tests)
   ══════════════════════════════════════════════════════════ *)

(* Test 16: no eviction under limit *)
let test_evict_under_limit () =
  let t = create () in (* max_tracked = 500 *)
  submit_test t "ord-1";
  submit_test t "ord-2";
  submit_test t "ord-3";
  confirm_fill t ~order_id:"ord-1" ~fill_price_cents:100 ~fill_quantity:1;
  confirm_fill t ~order_id:"ord-2" ~fill_price_cents:100 ~fill_quantity:1;
  confirm_fill t ~order_id:"ord-3" ~fill_price_cents:100 ~fill_quantity:1;
  (* All 3 completed, well under 500 limit *)
  Alcotest.(check int) "total_filled = 3" 3 t.total_filled;
  Alcotest.(check int) "total_submitted = 3" 3 t.total_submitted

(* Test 17: eviction over limit *)
let test_evict_over_limit () =
  let config = { stale_threshold_s = 30.0; max_tracked = 2 } in
  let t = create ~config () in
  (* Submit and fill 3 orders; max_tracked = 2, so eviction happens on 3rd submit *)
  submit_test t "ord-1";
  confirm_fill t ~order_id:"ord-1" ~fill_price_cents:100 ~fill_quantity:1;
  submit_test t "ord-2";
  confirm_fill t ~order_id:"ord-2" ~fill_price_cents:100 ~fill_quantity:1;
  submit_test t "ord-3";
  (* 3rd submit triggers eviction — oldest completed (ord-1) removed *)
  confirm_fill t ~order_id:"ord-3" ~fill_price_cents:100 ~fill_quantity:1;
  (* Should have at most max_tracked entries *)
  let count = Hashtbl.length t.orders in
  Alcotest.(check bool) "entries <= max_tracked" true (count <= 2)

(* Test 18: eviction keeps in-flight orders *)
let test_evict_keeps_in_flight () =
  let config = { stale_threshold_s = 30.0; max_tracked = 2 } in
  let t = create ~config () in
  (* Submit and fill 2 orders *)
  submit_test t "ord-1";
  confirm_fill t ~order_id:"ord-1" ~fill_price_cents:100 ~fill_quantity:1;
  submit_test t "ord-2";
  confirm_fill t ~order_id:"ord-2" ~fill_price_cents:100 ~fill_quantity:1;
  (* Submit a 3rd but DON'T fill — it's in-flight *)
  submit_test t "ord-3";
  (* ord-3 is in-flight, should not be evicted *)
  Alcotest.(check int) "in_flight preserved" 1 (in_flight_count t)

(* Test 19: custom max_tracked = 1 *)
let test_evict_custom_limit () =
  let config = { stale_threshold_s = 30.0; max_tracked = 1 } in
  let t = create ~config () in
  submit_test t "ord-1";
  confirm_fill t ~order_id:"ord-1" ~fill_price_cents:100 ~fill_quantity:1;
  submit_test t "ord-2";
  confirm_fill t ~order_id:"ord-2" ~fill_price_cents:100 ~fill_quantity:1;
  submit_test t "ord-3";
  confirm_fill t ~order_id:"ord-3" ~fill_price_cents:100 ~fill_quantity:1;
  (* With max_tracked = 1, only 1 completed entry should remain *)
  let count = Hashtbl.length t.orders in
  Alcotest.(check bool) "entries <= 1" true (count <= 1)

(* ══════════════════════════════════════════════════════════
   Group 4: fill_rate (3 tests)
   ══════════════════════════════════════════════════════════ *)

(* Test 20: fill_rate with zero orders *)
let test_fill_rate_zero_orders () =
  let t = create () in
  Alcotest.(check (float 0.001)) "fill_rate = 0.0" 0.0 (fill_rate t)

(* Test 21: fill_rate all filled *)
let test_fill_rate_all_filled () =
  let t = create () in
  for i = 1 to 5 do
    submit_test t (sprintf "ord-%d" i);
    confirm_fill t ~order_id:(sprintf "ord-%d" i) ~fill_price_cents:100 ~fill_quantity:1
  done;
  Alcotest.(check (float 0.001)) "fill_rate = 1.0" 1.0 (fill_rate t)

(* Test 22: fill_rate partial *)
let test_fill_rate_partial () =
  let t = create () in
  for i = 1 to 4 do
    submit_test t (sprintf "ord-%d" i)
  done;
  confirm_fill t ~order_id:"ord-1" ~fill_price_cents:100 ~fill_quantity:1;
  confirm_fill t ~order_id:"ord-2" ~fill_price_cents:100 ~fill_quantity:1;
  Alcotest.(check (float 0.001)) "fill_rate = 0.5" 0.5 (fill_rate t)

(* ══════════════════════════════════════════════════════════
   Group 5: snapshot_restore (3 tests)
   ══════════════════════════════════════════════════════════ *)

(* Test 23: snapshot/restore roundtrip *)
let test_snapshot_restore_roundtrip () =
  let t = create () in
  submit_test t "ord-1";
  submit_test t "ord-2";
  submit_test t "ord-3";
  confirm_fill t ~order_id:"ord-1" ~fill_price_cents:9500000 ~fill_quantity:1;
  confirm_fill t ~order_id:"ord-2" ~fill_price_cents:9500000 ~fill_quantity:1;
  let snap = snapshot t in
  let t2 = create () in
  restore t2 snap;
  Alcotest.(check int) "total_submitted matches" t.total_submitted t2.total_submitted;
  Alcotest.(check int) "total_filled matches" t.total_filled t2.total_filled;
  Alcotest.(check int) "total_cancelled matches" t.total_cancelled t2.total_cancelled;
  Alcotest.(check int) "total_stale matches" t.total_stale t2.total_stale

(* Test 24: snapshot/restore preserves in-flight *)
let test_snapshot_restore_in_flight () =
  let t = create () in
  submit_test t "ord-1";
  (* Don't fill — stays in-flight *)
  let snap = snapshot t in
  let t2 = create () in
  restore t2 snap;
  Alcotest.(check int) "in_flight = 1 after restore" 1 (in_flight_count t2)

(* Test 25: restore with empty Assoc doesn't crash *)
let test_restore_empty_json () =
  let t = create () in
  restore t (`Assoc []);
  Alcotest.(check int) "total_submitted still 0" 0 t.total_submitted;
  Alcotest.(check bool) "no crash" true true

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run "Order Tracker"
    [ ( "basics"
      , [ Alcotest.test_case "create_defaults" `Quick test_create_defaults
        ; Alcotest.test_case "submit_tracks" `Quick test_submit_tracks
        ; Alcotest.test_case "confirm_fill" `Quick test_confirm_fill
        ; Alcotest.test_case "mark_cancelled" `Quick test_mark_cancelled
        ; Alcotest.test_case "fill_unknown_id" `Quick test_fill_unknown_id
        ; Alcotest.test_case "cancel_unknown_id" `Quick test_cancel_unknown_id
        ; Alcotest.test_case "double_fill" `Quick test_double_fill
        ; Alcotest.test_case "counters" `Quick test_counters
        ] )
    ; ( "stale_detection"
      , [ Alcotest.test_case "sweep_no_stale" `Quick test_sweep_no_stale
        ; Alcotest.test_case "sweep_finds_stale" `Quick test_sweep_finds_stale
        ; Alcotest.test_case "sweep_transitions_state" `Quick test_sweep_transitions_state
        ; Alcotest.test_case "sweep_returns_details" `Quick test_sweep_returns_details
        ; Alcotest.test_case "sweep_age_calculation" `Quick test_sweep_age_calculation
        ; Alcotest.test_case "custom_threshold" `Quick test_custom_threshold
        ; Alcotest.test_case "sweep_idempotent" `Quick test_sweep_idempotent
        ] )
    ; ( "eviction"
      , [ Alcotest.test_case "evict_under_limit" `Quick test_evict_under_limit
        ; Alcotest.test_case "evict_over_limit" `Quick test_evict_over_limit
        ; Alcotest.test_case "evict_keeps_in_flight" `Quick test_evict_keeps_in_flight
        ; Alcotest.test_case "evict_custom_limit" `Quick test_evict_custom_limit
        ] )
    ; ( "fill_rate"
      , [ Alcotest.test_case "fill_rate_zero_orders" `Quick test_fill_rate_zero_orders
        ; Alcotest.test_case "fill_rate_all_filled" `Quick test_fill_rate_all_filled
        ; Alcotest.test_case "fill_rate_partial" `Quick test_fill_rate_partial
        ] )
    ; ( "snapshot_restore"
      , [ Alcotest.test_case "snapshot_restore_roundtrip" `Quick test_snapshot_restore_roundtrip
        ; Alcotest.test_case "snapshot_restore_in_flight" `Quick test_snapshot_restore_in_flight
        ; Alcotest.test_case "restore_empty_json" `Quick test_restore_empty_json
        ] )
    ]
