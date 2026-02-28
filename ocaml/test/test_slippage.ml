(** Tests for slippage.ml — execution slippage tracker. *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_trading

(* ── Helpers ─────────────────────────────────── *)

let btc_call =
  Option
    { underlying = "BTC"; strike_cents = 9500000; option_type = Call
    ; style = European
    ; expiry = Date.add_days (Date.today ~zone:Time_float.Zone.utc) 30
    ; multiplier = 1; exchange = Deribit }

let mk_signal price_cents : Strategy_intf.signal =
  { instrument = btc_call; side = Buy; price_cents; quantity = 1; reason = "test" }

let mk_fill side price_cents : fill =
  { order_id = "O-1"; instrument = btc_call; side; price_cents; quantity = 1
  ; timestamp = Time_ns.now (); fee_cents = 0 }

let check_float msg ~tol expected actual =
  if Float.compare (Float.abs (expected -. actual)) tol > 0
  then
    Alcotest.failf
      "%s: expected %.4f, got %.4f (tol=%.1e)"
      msg expected actual tol

(* ── 1. Empty tracker ────────────────────────── *)

let test_empty_tracker () =
  let t = Slippage.create () in
  check_float "mean = 0" ~tol:1e-10 0.0 (Slippage.mean_slippage_bps t);
  check_float "worst = 0" ~tol:1e-10 0.0 (Slippage.worst_slippage_bps t);
  Alcotest.(check int) "count = 0" 0 (Slippage.count t)

(* ── 2. Buy positive slippage (overpaid) ─────── *)

let test_buy_positive_slippage () =
  let t = Slippage.create () in
  let signal = mk_signal 100_00 in
  let fill = mk_fill Buy 102_00 in
  Slippage.record t ~signal ~fill;
  Alcotest.(check int) "count = 1" 1 (Slippage.count t);
  (* slippage_cents = 10200 - 10000 = 200. bps = 200/10000*10000 = 200.0 *)
  check_float "mean bps" ~tol:0.1 200.0 (Slippage.mean_slippage_bps t)

(* ── 3. Sell positive slippage (undersold) ───── *)

let test_sell_positive_slippage () =
  let t = Slippage.create () in
  let signal = { (mk_signal 100_00) with side = Sell } in
  let fill = mk_fill Sell 98_00 in
  Slippage.record t ~signal ~fill;
  (* slippage_cents = 10000 - 9800 = 200. bps = 200/10000*10000 = 200.0 *)
  check_float "sell slippage bps" ~tol:0.1 200.0 (Slippage.mean_slippage_bps t)

(* ── 4. Mean bps single record ───────────────── *)

let test_mean_bps_single () =
  let t = Slippage.create () in
  let signal = mk_signal 500_00 in
  let fill = mk_fill Buy 501_00 in
  Slippage.record t ~signal ~fill;
  (* slippage = 100 cents, bps = 100/50000*10000 = 20.0 *)
  check_float "single mean" ~tol:0.1 20.0 (Slippage.mean_slippage_bps t)

(* ── 5. Mean bps multiple records ────────────── *)

let test_mean_bps_multiple () =
  let t = Slippage.create () in
  (* Record 1: buy 100 → 102. slip=200 cents, bps = 200/10000*10000 = 200 *)
  Slippage.record t ~signal:(mk_signal 100_00) ~fill:(mk_fill Buy 102_00);
  (* Record 2: buy 100 → 100 (no slip). bps = 0 *)
  Slippage.record t ~signal:(mk_signal 100_00) ~fill:(mk_fill Buy 100_00);
  (* mean = (200 + 0) / 2 = 100.0 *)
  check_float "avg of 2" ~tol:0.1 100.0 (Slippage.mean_slippage_bps t)

(* ── 6. Worst bps ────────────────────────────── *)

let test_worst_bps () =
  let t = Slippage.create () in
  Slippage.record t ~signal:(mk_signal 100_00) ~fill:(mk_fill Buy 100_50);
  Slippage.record t ~signal:(mk_signal 100_00) ~fill:(mk_fill Buy 103_00);
  (* worst: 300/10000*10000 = 300.0 *)
  check_float "worst bps" ~tol:0.1 300.0 (Slippage.worst_slippage_bps t)

(* ── 7. Window eviction ──────────────────────── *)

let test_window_eviction () =
  let t = Slippage.create ~window:2 () in
  Slippage.record t ~signal:(mk_signal 100_00) ~fill:(mk_fill Buy 110_00);
  Slippage.record t ~signal:(mk_signal 100_00) ~fill:(mk_fill Buy 100_00);
  Slippage.record t ~signal:(mk_signal 100_00) ~fill:(mk_fill Buy 101_00);
  (* Only last 2 remain in window *)
  Alcotest.(check int) "window size" 2 (Slippage.count t)

(* ── 8. Mean by side filter ──────────────────── *)

let test_mean_by_side_filter () =
  let t = Slippage.create () in
  Slippage.record t ~signal:(mk_signal 100_00) ~fill:(mk_fill Buy 102_00);
  Slippage.record t ~signal:{ (mk_signal 100_00) with side = Sell }
    ~fill:(mk_fill Sell 99_00);
  let buy_mean = Slippage.mean_by_side t Buy in
  let sell_mean = Slippage.mean_by_side t Sell in
  (* Buy: slippage = 200 cents, bps = 200.0 *)
  check_float "buy mean" ~tol:0.1 200.0 buy_mean;
  (* Sell: slippage = 100 cents, bps = 100/10000*10000 = 100.0 *)
  check_float "sell mean" ~tol:0.1 100.0 sell_mean

(* ── Runner ──────────────────────────────────── *)

let () =
  Alcotest.run
    "slippage"
    [ ( "empty"
      , [ Alcotest.test_case "empty_tracker" `Quick test_empty_tracker ] )
    ; ( "slippage"
      , [ Alcotest.test_case "buy_positive" `Quick test_buy_positive_slippage
        ; Alcotest.test_case "sell_positive" `Quick test_sell_positive_slippage
        ] )
    ; ( "aggregates"
      , [ Alcotest.test_case "mean_single" `Quick test_mean_bps_single
        ; Alcotest.test_case "mean_multiple" `Quick test_mean_bps_multiple
        ; Alcotest.test_case "worst_bps" `Quick test_worst_bps
        ; Alcotest.test_case "window_eviction" `Quick test_window_eviction
        ; Alcotest.test_case "mean_by_side" `Quick test_mean_by_side_filter
        ] )
    ]
