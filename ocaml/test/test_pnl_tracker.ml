(** Tests for P&L tracker — realized/unrealized accumulation and snapshots. *)

open! Core

(* ── Helpers ───────────────────────────────── *)

let float_check = Alcotest.(float 0.001)
let _ = float_check  (* suppress unused warning *)

(* ── Test 1: initial_zero ────────────────── *)

let test_initial_zero () =
  let pt = Sibyl_trading.Pnl_tracker.create () in
  Alcotest.(check int) "realized" 0 pt.session_realized_cents;
  Alcotest.(check int) "unrealized" 0 pt.session_unrealized_cents;
  Alcotest.(check int) "fills" 0 pt.total_fills;
  Alcotest.(check int) "equity" 0 pt.last_equity_cents;
  Alcotest.(check int) "peak" 0 pt.peak_equity_cents;
  Alcotest.(check int) "trough" 0 pt.trough_equity_cents

(* ── Test 2: record_fill_positive ────────── *)

let test_record_fill_positive () =
  let pt = Sibyl_trading.Pnl_tracker.create () in
  Sibyl_trading.Pnl_tracker.record_fill pt ~realized_cents:500;
  Alcotest.(check int) "realized" 500 pt.session_realized_cents;
  Alcotest.(check int) "fills" 1 pt.total_fills

(* ── Test 3: record_fill_negative ────────── *)

let test_record_fill_negative () =
  let pt = Sibyl_trading.Pnl_tracker.create () in
  Sibyl_trading.Pnl_tracker.record_fill pt ~realized_cents:(-300);
  Alcotest.(check int) "realized" (-300) pt.session_realized_cents;
  Alcotest.(check int) "fills" 1 pt.total_fills

(* ── Test 4: multiple_fills ──────────────── *)

let test_multiple_fills () =
  let pt = Sibyl_trading.Pnl_tracker.create () in
  Sibyl_trading.Pnl_tracker.record_fill pt ~realized_cents:100;
  Sibyl_trading.Pnl_tracker.record_fill pt ~realized_cents:200;
  Sibyl_trading.Pnl_tracker.record_fill pt ~realized_cents:(-50);
  Alcotest.(check int) "realized" 250 pt.session_realized_cents;
  Alcotest.(check int) "fills" 3 pt.total_fills

(* ── Test 5: update_mark ─────────────────── *)

let test_update_mark () =
  let pt = Sibyl_trading.Pnl_tracker.create ~initial_equity_cents:10000 () in
  Sibyl_trading.Pnl_tracker.update_mark pt ~unrealized_cents:500 ~equity_cents:10500;
  Alcotest.(check int) "unrealized" 500 pt.session_unrealized_cents;
  Alcotest.(check int) "equity" 10500 pt.last_equity_cents

(* ── Test 6: peak_trough ─────────────────── *)

let test_peak_trough () =
  let pt = Sibyl_trading.Pnl_tracker.create ~initial_equity_cents:10000 () in
  Sibyl_trading.Pnl_tracker.update_mark pt ~unrealized_cents:500 ~equity_cents:10500;
  Alcotest.(check int) "peak after up" 10500 pt.peak_equity_cents;
  Sibyl_trading.Pnl_tracker.update_mark pt ~unrealized_cents:(-200) ~equity_cents:9800;
  Alcotest.(check int) "peak unchanged" 10500 pt.peak_equity_cents;
  Alcotest.(check int) "trough after down" 9800 pt.trough_equity_cents;
  Sibyl_trading.Pnl_tracker.update_mark pt ~unrealized_cents:0 ~equity_cents:10100;
  Alcotest.(check int) "trough unchanged" 9800 pt.trough_equity_cents

(* ── Test 7: drawdown ────────────────────── *)

let test_drawdown () =
  let pt = Sibyl_trading.Pnl_tracker.create ~initial_equity_cents:10000 () in
  Sibyl_trading.Pnl_tracker.update_mark pt ~unrealized_cents:1000 ~equity_cents:11000;
  Sibyl_trading.Pnl_tracker.update_mark pt ~unrealized_cents:(-500) ~equity_cents:9500;
  Alcotest.(check int) "drawdown" 1500
    (Sibyl_trading.Pnl_tracker.drawdown_cents pt)

(* ── Test 8: snapshot_restore ────────────── *)

let test_snapshot_restore () =
  let pt = Sibyl_trading.Pnl_tracker.create ~initial_equity_cents:5000 () in
  Sibyl_trading.Pnl_tracker.record_fill pt ~realized_cents:300;
  Sibyl_trading.Pnl_tracker.record_fill pt ~realized_cents:(-100);
  Sibyl_trading.Pnl_tracker.update_mark pt ~unrealized_cents:150 ~equity_cents:5350;
  let snap = Sibyl_trading.Pnl_tracker.snapshot pt in
  (* Restore into fresh tracker *)
  let pt2 = Sibyl_trading.Pnl_tracker.create () in
  Sibyl_trading.Pnl_tracker.restore pt2 snap;
  Alcotest.(check int) "realized" pt.session_realized_cents pt2.session_realized_cents;
  Alcotest.(check int) "unrealized" pt.session_unrealized_cents pt2.session_unrealized_cents;
  Alcotest.(check int) "fills" pt.total_fills pt2.total_fills;
  Alcotest.(check int) "equity" pt.last_equity_cents pt2.last_equity_cents;
  Alcotest.(check int) "peak" pt.peak_equity_cents pt2.peak_equity_cents;
  Alcotest.(check int) "trough" pt.trough_equity_cents pt2.trough_equity_cents

(* ── Test 9: initial_equity ──────────────── *)

let test_initial_equity () =
  let pt = Sibyl_trading.Pnl_tracker.create ~initial_equity_cents:50000 () in
  Alcotest.(check int) "equity" 50000 pt.last_equity_cents;
  Alcotest.(check int) "peak" 50000 pt.peak_equity_cents;
  Alcotest.(check int) "trough" 50000 pt.trough_equity_cents

(* ── Test 10: zero_fills ─────────────────── *)

let test_zero_fills () =
  let pt = Sibyl_trading.Pnl_tracker.create () in
  Alcotest.(check int) "0 fills" 0 pt.total_fills;
  Sibyl_trading.Pnl_tracker.record_fill pt ~realized_cents:0;
  Alcotest.(check int) "1 fill" 1 pt.total_fills;
  Sibyl_trading.Pnl_tracker.record_fill pt ~realized_cents:0;
  Alcotest.(check int) "2 fills" 2 pt.total_fills

(* ── Runner ────────────────────────────────── *)

let () =
  Alcotest.run
    "pnl_tracker"
    [ ( "basics"
      , [ Alcotest.test_case "initial_zero" `Quick test_initial_zero
        ; Alcotest.test_case "fill_positive" `Quick test_record_fill_positive
        ; Alcotest.test_case "fill_negative" `Quick test_record_fill_negative
        ; Alcotest.test_case "multiple_fills" `Quick test_multiple_fills
        ] )
    ; ( "mark"
      , [ Alcotest.test_case "update_mark" `Quick test_update_mark
        ; Alcotest.test_case "peak_trough" `Quick test_peak_trough
        ; Alcotest.test_case "drawdown" `Quick test_drawdown
        ] )
    ; ( "persistence"
      , [ Alcotest.test_case "snapshot_restore" `Quick test_snapshot_restore
        ; Alcotest.test_case "initial_equity" `Quick test_initial_equity
        ; Alcotest.test_case "zero_fills" `Quick test_zero_fills
        ] )
    ]
