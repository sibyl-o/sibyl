(** Tests for position reconciliation — detects and optionally corrects
    position drift between local and exchange state. *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_trading

(* ── Helpers ─────────────────────────────────── *)

let btc_perp =
  Future { underlying = "BTC"
         ; expiry = Perpetual
         ; multiplier = 1
         ; tick_size_cents = 1
         ; exchange = Deribit }

let eth_perp =
  Future { underlying = "ETH"
         ; expiry = Perpetual
         ; multiplier = 1
         ; tick_size_cents = 1
         ; exchange = Deribit }

let make_pos inst qty =
  { instrument = inst
  ; quantity = qty
  ; avg_price_cents = 5000_00
  ; unrealized_pnl_cents = 0
  }

(* ── Test 1: No mismatches when positions agree ── *)

let test_reconcile_match () =
  let local = [ make_pos btc_perp 5; make_pos eth_perp (-3) ] in
  let exchange = [ make_pos btc_perp 5; make_pos eth_perp (-3) ] in
  let mismatches = Reconciliation.reconcile ~local ~exchange in
  Alcotest.(check int) "no mismatches" 0 (List.length mismatches)

(* ── Test 2: Detects quantity mismatch ────────── *)

let test_reconcile_qty_mismatch () =
  let local = [ make_pos btc_perp 5 ] in
  let exchange = [ make_pos btc_perp 8 ] in
  let mismatches = Reconciliation.reconcile ~local ~exchange in
  Alcotest.(check int) "1 mismatch" 1 (List.length mismatches);
  let mm = List.hd_exn mismatches in
  Alcotest.(check int) "local 5" 5 mm.local_qty;
  Alcotest.(check int) "exchange 8" 8 mm.exchange_qty;
  Alcotest.(check int) "delta +3" 3 mm.delta_qty

(* ── Test 3: Missing local position ──────────── *)

let test_reconcile_missing_local () =
  let local = [] in
  let exchange = [ make_pos btc_perp 5 ] in
  let mismatches = Reconciliation.reconcile ~local ~exchange in
  Alcotest.(check int) "1 mismatch" 1 (List.length mismatches);
  let mm = List.hd_exn mismatches in
  Alcotest.(check int) "local 0" 0 mm.local_qty;
  Alcotest.(check int) "exchange 5" 5 mm.exchange_qty

(* ── Test 4: Missing exchange position ────────── *)

let test_reconcile_missing_exchange () =
  let local = [ make_pos btc_perp 5 ] in
  let exchange = [] in
  let mismatches = Reconciliation.reconcile ~local ~exchange in
  Alcotest.(check int) "1 mismatch" 1 (List.length mismatches);
  let mm = List.hd_exn mismatches in
  Alcotest.(check int) "local 5" 5 mm.local_qty;
  Alcotest.(check int) "exchange 0" 0 mm.exchange_qty;
  Alcotest.(check int) "delta -5" (-5) mm.delta_qty

(* ── Test 5: Fix generates corrective signal ──── *)

let test_fix_generates_signal () =
  let mismatches : Reconciliation.mismatch list =
    [ { instrument = btc_perp; local_qty = 5; exchange_qty = 8; delta_qty = 3 } ]
  in
  let signals = Reconciliation.report_and_fix ~mismatches ~flatten:true in
  Alcotest.(check int) "1 fix signal" 1 (List.length signals);
  let sig_ = List.hd_exn signals in
  Alcotest.(check bool) "buy to close delta" true
    ([%compare.equal: side] sig_.side Buy);
  Alcotest.(check int) "qty 3" 3 sig_.quantity

(* ── Test 6: No flatten → no signals ──────────── *)

let test_fix_no_flatten () =
  let mismatches : Reconciliation.mismatch list =
    [ { instrument = btc_perp; local_qty = 5; exchange_qty = 8; delta_qty = 3 } ]
  in
  let signals = Reconciliation.report_and_fix ~mismatches ~flatten:false in
  Alcotest.(check int) "no fix signals" 0 (List.length signals)

(* ── Test 7: Multiple instruments mixed ────────── *)

let test_reconcile_multiple () =
  let local = [ make_pos btc_perp 5; make_pos eth_perp (-3) ] in
  let exchange = [ make_pos btc_perp 5; make_pos eth_perp (-1) ] in
  let mismatches = Reconciliation.reconcile ~local ~exchange in
  Alcotest.(check int) "1 mismatch (ETH)" 1 (List.length mismatches);
  let mm = List.hd_exn mismatches in
  Alcotest.(check int) "delta +2" 2 mm.delta_qty

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "reconciliation"
    [ ( "reconcile"
      , [ Alcotest.test_case "match" `Quick test_reconcile_match
        ; Alcotest.test_case "qty_mismatch" `Quick test_reconcile_qty_mismatch
        ; Alcotest.test_case "missing_local" `Quick test_reconcile_missing_local
        ; Alcotest.test_case "missing_exchange" `Quick test_reconcile_missing_exchange
        ; Alcotest.test_case "multiple" `Quick test_reconcile_multiple
        ] )
    ; ( "fix"
      , [ Alcotest.test_case "generates_signal" `Quick test_fix_generates_signal
        ; Alcotest.test_case "no_flatten" `Quick test_fix_no_flatten
        ] )
    ]
