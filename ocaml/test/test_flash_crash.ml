(** Tests for flash crash detector (CUSUM + VPIN + spread blow-out). *)

open! Core
open Sibyl_risk

(* ── Helpers ─────────────────────────────────── *)

let cfg = Flash_crash.default_config

(** Create a detector with a short cooldown for testing. *)
let make ?(cooldown_s = 0.1) () =
  Flash_crash.create { cfg with cooldown_s }

let level_to_string = function
  | Flash_crash.Ok -> "Ok"
  | Flash_crash.Warning -> "Warning"
  | Flash_crash.Critical -> "Critical"

let level_eq a b =
  String.equal (level_to_string a) (level_to_string b)

let level_testable =
  Alcotest.testable
    (fun fmt l -> Format.fprintf fmt "%s" (level_to_string l))
    level_eq

(* ── Test 1: create returns Ok level ─────────── *)

let test_create_ok () =
  let t = make () in
  let s = Flash_crash.status t in
  Alcotest.(check level_testable) "initial Ok" Flash_crash.Ok s.level;
  Alcotest.(check (list string)) "no signals" [] s.active_signals;
  Alcotest.(check bool) "not in cooldown" false s.in_cooldown

(* ── Test 2: normal updates stay Ok ──────────── *)

let test_normal_updates_ok () =
  let t = make () in
  (* Feed normal-sized price moves with low spread and low VPIN *)
  for i = 1 to 20 do
    let price = 100.0 +. (Float.of_int i *. 0.1) in
    let _s = Flash_crash.update t ~price ~spread_bps:5.0 ~vpin:0.3 in
    ()
  done;
  let s = Flash_crash.status t in
  Alcotest.(check level_testable) "still Ok" Flash_crash.Ok s.level

(* ── Test 3: large price drop triggers CUSUM ─── *)

let test_cusum_trigger () =
  (* Test thresholds recalibrated for log-return CUSUM (post-audit fix):
     baseline tiny moves, then a -50% drop = log_return ≈ -0.69 which
     easily exceeds threshold 0.3 at drift 0.01. *)
  let t = Flash_crash.create
    { cfg with cusum_threshold = 0.3; cusum_drift = 0.01; cooldown_s = 0.1 }
  in
  for i = 1 to 10 do
    let price = 100.0 +. (Float.of_int i *. 0.01) in
    ignore (Flash_crash.update t ~price ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status)
  done;
  let s = Flash_crash.update t ~price:50.0 ~spread_bps:5.0 ~vpin:0.3 in
  Alcotest.(check bool) "cusum in signals" true
    (List.mem s.active_signals "cusum" ~equal:String.equal)

(* ── Test 4: spread blowout triggers spread ──── *)

let test_spread_blowout () =
  let t = Flash_crash.create
    { cfg with spread_multiplier = 3.0; spread_baseline_window = 5; cooldown_s = 0.1 }
  in
  (* Build a baseline at spread=5 *)
  for _ = 1 to 5 do
    ignore (Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status)
  done;
  (* Spread blowout: 20 > 5 * 3.0 *)
  let s = Flash_crash.update t ~price:100.0 ~spread_bps:20.0 ~vpin:0.3 in
  Alcotest.(check bool) "spread in signals" true
    (List.mem s.active_signals "spread" ~equal:String.equal)

(* ── Test 5: high VPIN triggers vpin signal ──── *)

let test_vpin_trigger () =
  let t = make () in
  (* First update to establish last_price *)
  ignore (Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status);
  let s = Flash_crash.update t ~price:100.1 ~spread_bps:5.0 ~vpin:0.95 in
  Alcotest.(check bool) "vpin in signals" true
    (List.mem s.active_signals "vpin" ~equal:String.equal)

(* ── Test 6: 1 signal = Warning ──────────────── *)

let test_one_signal_warning () =
  let t = make () in
  ignore (Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status);
  (* Only VPIN high, spread normal, small price move *)
  let s = Flash_crash.update t ~price:100.1 ~spread_bps:5.0 ~vpin:0.95 in
  Alcotest.(check level_testable) "warning" Flash_crash.Warning s.level;
  Alcotest.(check int) "1 signal" 1 (List.length s.active_signals)

(* ── Test 7: 2 signals = Critical ────────────── *)

let test_two_signals_critical () =
  let t = Flash_crash.create
    { cfg with cusum_threshold = 2.0; cusum_drift = 0.1
    ; spread_baseline_window = 5; cooldown_s = 0.1 }
  in
  (* Build spread baseline *)
  for _ = 1 to 5 do
    ignore (Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status)
  done;
  (* VPIN high + spread blowout (2 signals) *)
  let s = Flash_crash.update t ~price:100.0 ~spread_bps:20.0 ~vpin:0.95 in
  Alcotest.(check level_testable) "critical" Flash_crash.Critical s.level;
  Alcotest.(check bool) ">= 2 signals" true (List.length s.active_signals >= 2)

(* ── Test 8: 3 signals = Critical ────────────── *)

let test_three_signals_critical () =
  let t = Flash_crash.create
    { cfg with cusum_threshold = 0.3; cusum_drift = 0.01
    ; spread_baseline_window = 5; cooldown_s = 0.1 }
  in
  (* Build baseline with stable prices and spreads *)
  for i = 1 to 10 do
    let price = 100.0 +. (Float.of_int i *. 0.01) in
    ignore (Flash_crash.update t ~price ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status)
  done;
  (* All three: price crash + high VPIN + spread blowout *)
  let s = Flash_crash.update t ~price:50.0 ~spread_bps:20.0 ~vpin:0.95 in
  Alcotest.(check level_testable) "critical" Flash_crash.Critical s.level;
  Alcotest.(check int) "3 signals" 3 (List.length s.active_signals)

(* ── Test 9: Critical sets cooldown ──────────── *)

let test_critical_sets_cooldown () =
  let t = Flash_crash.create
    { cfg with spread_baseline_window = 5; cooldown_s = 60.0 }
  in
  (* Build baseline *)
  for _ = 1 to 5 do
    ignore (Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status)
  done;
  (* Two signals: VPIN + spread → Critical *)
  let _s = Flash_crash.update t ~price:100.0 ~spread_bps:20.0 ~vpin:0.95 in
  Alcotest.(check bool) "in cooldown" true (Flash_crash.in_cooldown t)

(* ── Test 10: during cooldown returns Critical ── *)

let test_cooldown_returns_critical () =
  let t = Flash_crash.create
    { cfg with spread_baseline_window = 5; cooldown_s = 60.0 }
  in
  (* Build baseline *)
  for _ = 1 to 5 do
    ignore (Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status)
  done;
  (* Trigger cooldown *)
  ignore (Flash_crash.update t ~price:100.0 ~spread_bps:20.0 ~vpin:0.95 : Flash_crash.status);
  (* Normal update during cooldown *)
  let s = Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 in
  Alcotest.(check level_testable) "still critical" Flash_crash.Critical s.level;
  Alcotest.(check bool) "in_cooldown flag" true s.in_cooldown

(* ── Test 11: reset clears cooldown ──────────── *)

let test_reset_clears_cooldown () =
  let t = Flash_crash.create
    { cfg with spread_baseline_window = 5; cooldown_s = 60.0 }
  in
  for _ = 1 to 5 do
    ignore (Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status)
  done;
  (* Trigger cooldown *)
  ignore (Flash_crash.update t ~price:100.0 ~spread_bps:20.0 ~vpin:0.95 : Flash_crash.status);
  Alcotest.(check bool) "in cooldown" true (Flash_crash.in_cooldown t);
  Flash_crash.reset t;
  Alcotest.(check bool) "cooldown cleared" false (Flash_crash.in_cooldown t);
  let s = Flash_crash.status t in
  Alcotest.(check level_testable) "Ok after reset" Flash_crash.Ok s.level

(* ── Test 12: CUSUM resets after trigger ─────── *)

let test_cusum_resets_after_trigger () =
  (* Thresholds retuned for log-return CUSUM *)
  let t = Flash_crash.create
    { cfg with cusum_threshold = 0.3; cusum_drift = 0.01; cooldown_s = 0.0 }
  in
  (* Baseline *)
  for i = 1 to 10 do
    let price = 100.0 +. (Float.of_int i *. 0.01) in
    ignore (Flash_crash.update t ~price ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status)
  done;
  (* Trigger CUSUM with large drop *)
  let s1 = Flash_crash.update t ~price:50.0 ~spread_bps:5.0 ~vpin:0.3 in
  Alcotest.(check bool) "cusum triggered" true
    (List.mem s1.active_signals "cusum" ~equal:String.equal);
  (* After trigger, accumulators AND mean are reset.
     A small price move should NOT re-trigger. *)
  let s2 = Flash_crash.update t ~price:50.1 ~spread_bps:5.0 ~vpin:0.3 in
  Alcotest.(check bool) "cusum NOT re-triggered" false
    (List.mem s2.active_signals "cusum" ~equal:String.equal)

(* ── Test 13: status returns current level ───── *)

let test_status_current () =
  let t = make () in
  let s1 = Flash_crash.status t in
  Alcotest.(check level_testable) "initial Ok" Flash_crash.Ok s1.level;
  (* Trigger warning via VPIN *)
  ignore (Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status);
  ignore (Flash_crash.update t ~price:100.1 ~spread_bps:5.0 ~vpin:0.95 : Flash_crash.status);
  let s2 = Flash_crash.status t in
  Alcotest.(check level_testable) "warning via status" Flash_crash.Warning s2.level

(* ── Test 14: normal updates below thresholds ── *)

let test_below_thresholds () =
  let t = Flash_crash.create
    { cfg with spread_baseline_window = 5; cooldown_s = 0.1 }
  in
  (* Build baseline *)
  for _ = 1 to 5 do
    ignore (Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status)
  done;
  (* All values safely below thresholds *)
  let s = Flash_crash.update t ~price:100.05 ~spread_bps:5.5 ~vpin:0.5 in
  Alcotest.(check level_testable) "Ok" Flash_crash.Ok s.level;
  Alcotest.(check (list string)) "no signals" [] s.active_signals

(* ── Test 15: spread baseline not polluted ───── *)

let test_spread_baseline_not_polluted () =
  let t = Flash_crash.create
    { cfg with spread_multiplier = 3.0; spread_baseline_window = 3; cooldown_s = 0.0 }
  in
  (* Build baseline: 3 observations at spread=5 *)
  for _ = 1 to 3 do
    ignore (Flash_crash.update t ~price:100.0 ~spread_bps:5.0 ~vpin:0.3 : Flash_crash.status)
  done;
  (* First blowout at 20 — should trigger (20 > 5 * 3) *)
  let s1 = Flash_crash.update t ~price:100.0 ~spread_bps:20.0 ~vpin:0.3 in
  Alcotest.(check bool) "spread triggered" true
    (List.mem s1.active_signals "spread" ~equal:String.equal);
  (* After the blowout is pushed into baseline, median shifts.
     But a second normal spread should NOT trigger. *)
  let s2 = Flash_crash.update t ~price:100.0 ~spread_bps:6.0 ~vpin:0.3 in
  Alcotest.(check bool) "no spread on normal" false
    (List.mem s2.active_signals "spread" ~equal:String.equal)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run "flash_crash"
    [ ( "create"
      , [ Alcotest.test_case "returns_ok" `Quick test_create_ok ] )
    ; ( "normal"
      , [ Alcotest.test_case "stays_ok" `Quick test_normal_updates_ok
        ; Alcotest.test_case "below_thresholds" `Quick test_below_thresholds
        ] )
    ; ( "cusum"
      , [ Alcotest.test_case "trigger" `Quick test_cusum_trigger
        ; Alcotest.test_case "resets_after" `Quick test_cusum_resets_after_trigger
        ] )
    ; ( "vpin"
      , [ Alcotest.test_case "trigger" `Quick test_vpin_trigger ] )
    ; ( "spread"
      , [ Alcotest.test_case "blowout" `Quick test_spread_blowout
        ; Alcotest.test_case "baseline_not_polluted" `Quick test_spread_baseline_not_polluted
        ] )
    ; ( "levels"
      , [ Alcotest.test_case "1_signal_warning" `Quick test_one_signal_warning
        ; Alcotest.test_case "2_signals_critical" `Quick test_two_signals_critical
        ; Alcotest.test_case "3_signals_critical" `Quick test_three_signals_critical
        ] )
    ; ( "cooldown"
      , [ Alcotest.test_case "sets_cooldown" `Quick test_critical_sets_cooldown
        ; Alcotest.test_case "returns_critical" `Quick test_cooldown_returns_critical
        ; Alcotest.test_case "reset_clears" `Quick test_reset_clears_cooldown
        ] )
    ; ( "status"
      , [ Alcotest.test_case "current" `Quick test_status_current ] )
    ]
