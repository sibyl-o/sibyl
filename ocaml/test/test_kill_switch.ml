(** Tests for kill switch auto-triggers (daily loss, drawdown, consecutive errors). *)

open! Core

(* ── Helpers ─────────────────────────────────── *)

let default_ks ?(equity = 10_000_00) () =
  Sibyl_risk.Kill_switch.create ~initial_equity_cents:equity ()

let custom_ks ~equity ~config () =
  Sibyl_risk.Kill_switch.create ~initial_equity_cents:equity ~config ()

(* ── Test 1: Default config values ───────────── *)

let test_create_defaults () =
  let ks = default_ks () in
  Alcotest.(check bool) "not killed" false (Sibyl_risk.Kill_switch.is_killed ks);
  Alcotest.(check bool) "no reason" true
    (Option.is_none (Sibyl_risk.Kill_switch.reason ks));
  let status = Sibyl_risk.Kill_switch.status ks in
  Alcotest.(check string) "peak"
    "1000000" (List.Assoc.find_exn status ~equal:String.equal "peak_equity_cents");
  Alcotest.(check string) "current"
    "1000000" (List.Assoc.find_exn status ~equal:String.equal "current_equity_cents");
  Alcotest.(check string) "day_start"
    "1000000" (List.Assoc.find_exn status ~equal:String.equal "day_start_equity_cents");
  Alcotest.(check string) "errors"
    "0" (List.Assoc.find_exn status ~equal:String.equal "consecutive_errors")

(* ── Test 2: create_simple backward compat ───── *)

let test_create_simple_compat () =
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  Alcotest.(check bool) "not killed" false (Sibyl_risk.Kill_switch.is_killed ks);
  match Sibyl_risk.Kill_switch.check ks with
  | Ok () -> ()
  | Error e -> Alcotest.fail (sprintf "expected Ok, got Error: %s" e)

(* ── Test 3: Manual trip ─────────────────────── *)

let test_manual_trip () =
  let ks = default_ks () in
  Sibyl_risk.Kill_switch.trip ks ~reason:"manual halt";
  Alcotest.(check bool) "killed" true (Sibyl_risk.Kill_switch.is_killed ks);
  Alcotest.(check (option string)) "reason"
    (Some "manual halt") (Sibyl_risk.Kill_switch.reason ks)

(* ── Test 4: Reset clears state ──────────────── *)

let test_reset () =
  let ks = default_ks () in
  (* Trigger then reset *)
  Sibyl_risk.Kill_switch.trip ks ~reason:"test";
  Sibyl_risk.Kill_switch.reset ks;
  Alcotest.(check bool) "not killed after reset" false
    (Sibyl_risk.Kill_switch.is_killed ks);
  Alcotest.(check bool) "no reason" true
    (Option.is_none (Sibyl_risk.Kill_switch.reason ks));
  (* Peak preserved *)
  let status = Sibyl_risk.Kill_switch.status ks in
  Alcotest.(check string) "peak preserved"
    "1000000" (List.Assoc.find_exn status ~equal:String.equal "peak_equity_cents")

(* ── Test 5: Check Ok when not tripped ───────── *)

let test_check_ok () =
  let ks = default_ks () in
  match Sibyl_risk.Kill_switch.check ks with
  | Ok () -> ()
  | Error e -> Alcotest.fail (sprintf "expected Ok: %s" e)

(* ── Test 6: Check killed ────────────────────── *)

let test_check_killed () =
  let ks = default_ks () in
  Sibyl_risk.Kill_switch.trip ks ~reason:"test halt";
  match Sibyl_risk.Kill_switch.check ks with
  | Error msg ->
    Alcotest.(check bool) "contains reason" true
      (String.is_substring msg ~substring:"test halt")
  | Ok () -> Alcotest.fail "expected Error"

(* ── Test 7: Daily loss triggers ─────────────── *)

let test_daily_loss_triggers () =
  let ks = default_ks ~equity:10_000_00 () in
  (* Lose 11% of day-start equity *)
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:8_900_00 in
  Alcotest.(check bool) "triggered" true (Option.is_some result);
  Alcotest.(check bool) "killed" true (Sibyl_risk.Kill_switch.is_killed ks);
  let reason = Option.value_exn (Sibyl_risk.Kill_switch.reason ks) in
  Alcotest.(check bool) "reason mentions daily" true
    (String.is_substring reason ~substring:"daily loss")

(* ── Test 8: Daily loss within threshold ─────── *)

let test_daily_loss_within_threshold () =
  let ks = default_ks ~equity:10_000_00 () in
  (* Lose 9% — within 10% limit *)
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:9_100_00 in
  Alcotest.(check bool) "not triggered" true (Option.is_none result);
  Alcotest.(check bool) "not killed" false (Sibyl_risk.Kill_switch.is_killed ks)

(* ── Test: non-positive (failed-fetch) equity must NOT trip ──── *)

let test_zero_equity_ignored () =
  let ks = default_ks ~equity:10_000_00 () in
  (* Callers default a failed balance fetch to total_equity_cents = 0; feeding
     that 0 must be ignored, not read as a -100% daily loss / 100% drawdown. *)
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:0 in
  Alcotest.(check bool) "zero equity ignored (no trigger)" true (Option.is_none result);
  Alcotest.(check bool) "not killed on zero equity" false (Sibyl_risk.Kill_switch.is_killed ks);
  (* State was not corrupted: a real 11% loss afterward still trips, proving
     day-start was preserved (not clobbered to 0 by the ignored reading). *)
  let result2 = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:8_900_00 in
  Alcotest.(check bool) "real loss after zero still trips" true (Option.is_some result2);
  Alcotest.(check bool) "killed on real loss" true (Sibyl_risk.Kill_switch.is_killed ks)

(* ── Test 9: Drawdown triggers ───────────────── *)

let test_drawdown_triggers () =
  let ks = default_ks ~equity:10_000_00 () in
  (* First push peak higher *)
  ignore (Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:12_000_00
    : Sibyl_risk.Kill_switch.event option);
  (* Now drawdown 21% from peak of 12000 → 9480 *)
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:9_480_00 in
  Alcotest.(check bool) "triggered" true (Option.is_some result);
  let reason = Option.value_exn (Sibyl_risk.Kill_switch.reason ks) in
  Alcotest.(check bool) "reason mentions drawdown" true
    (String.is_substring reason ~substring:"drawdown")

(* ── Test 10: Drawdown within threshold ──────── *)

let test_drawdown_within_threshold () =
  let ks = default_ks ~equity:10_000_00 () in
  ignore (Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:12_000_00
    : Sibyl_risk.Kill_switch.event option);
  (* 19% drawdown from 12000 = 9720 — within 20% limit *)
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:9_720_00 in
  Alcotest.(check bool) "not triggered" true (Option.is_none result);
  Alcotest.(check bool) "not killed" false (Sibyl_risk.Kill_switch.is_killed ks)

(* ── Test 11: Peak updates ───────────────────── *)

let test_peak_updates () =
  let ks = default_ks ~equity:10_000_00 () in
  ignore (Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:11_000_00
    : Sibyl_risk.Kill_switch.event option);
  ignore (Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:10_500_00
    : Sibyl_risk.Kill_switch.event option);
  ignore (Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:12_000_00
    : Sibyl_risk.Kill_switch.event option);
  let status = Sibyl_risk.Kill_switch.status ks in
  Alcotest.(check string) "peak is 12000_00"
    "1200000" (List.Assoc.find_exn status ~equal:String.equal "peak_equity_cents")

(* ── Test 12: Consecutive errors ─────────────── *)

let test_consecutive_errors () =
  let ks = default_ks () in
  for _ = 1 to 9 do
    ignore (Sibyl_risk.Kill_switch.record_error ks
      : Sibyl_risk.Kill_switch.event option)
  done;
  Alcotest.(check bool) "not killed at 9" false (Sibyl_risk.Kill_switch.is_killed ks);
  let result = Sibyl_risk.Kill_switch.record_error ks in
  Alcotest.(check bool) "triggered at 10" true (Option.is_some result);
  Alcotest.(check bool) "killed" true (Sibyl_risk.Kill_switch.is_killed ks)

(* ── Test 13: Error reset on success ─────────── *)

let test_error_reset_on_success () =
  let ks = default_ks () in
  for _ = 1 to 8 do
    ignore (Sibyl_risk.Kill_switch.record_error ks
      : Sibyl_risk.Kill_switch.event option)
  done;
  Sibyl_risk.Kill_switch.record_success ks;
  (* After reset, 10 more errors needed *)
  for _ = 1 to 9 do
    ignore (Sibyl_risk.Kill_switch.record_error ks
      : Sibyl_risk.Kill_switch.event option)
  done;
  Alcotest.(check bool) "not killed at 9" false (Sibyl_risk.Kill_switch.is_killed ks)

(* ── Test 14: 9 errors no trigger ────────────── *)

let test_9_errors_no_trigger () =
  let ks = default_ks () in
  for _ = 1 to 9 do
    ignore (Sibyl_risk.Kill_switch.record_error ks
      : Sibyl_risk.Kill_switch.event option)
  done;
  Alcotest.(check bool) "not killed" false (Sibyl_risk.Kill_switch.is_killed ks)

(* ── Test 15: New trading day resets ─────────── *)

let test_new_trading_day_resets () =
  let ks = default_ks ~equity:10_000_00 () in
  (* Simulate loss *)
  ignore (Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:9_500_00
    : Sibyl_risk.Kill_switch.event option);
  (* New day resets day_start *)
  Sibyl_risk.Kill_switch.new_trading_day ks ~equity_cents:(Some 9_500_00);
  let status = Sibyl_risk.Kill_switch.status ks in
  Alcotest.(check string) "day_start updated"
    "950000" (List.Assoc.find_exn status ~equal:String.equal "day_start_equity_cents")

(* ── Test 16: Already triggered → None ───────── *)

let test_already_triggered_no_double () =
  let ks = default_ks ~equity:10_000_00 () in
  Sibyl_risk.Kill_switch.trip ks ~reason:"first";
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:5_000_00 in
  Alcotest.(check bool) "returns None" true (Option.is_none result)

(* ── Test 17: Event recorded ─────────────────── *)

let test_event_recorded () =
  let ks = default_ks ~equity:10_000_00 () in
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:8_900_00 in
  Alcotest.(check bool) "event returned" true (Option.is_some result);
  let ev = Option.value_exn result in
  Alcotest.(check bool) "reason in event" true
    (String.is_substring ev.reason ~substring:"daily loss");
  Alcotest.(check int) "equity at trigger" 8_900_00 ev.equity_at_trigger_cents

(* ── Test 18: Multiple events after reset ────── *)

let test_multiple_events_after_reset () =
  let ks = default_ks ~equity:10_000_00 () in
  (* First trigger *)
  ignore (Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:8_900_00
    : Sibyl_risk.Kill_switch.event option);
  Sibyl_risk.Kill_switch.reset ks;
  (* Second trigger via errors *)
  for _ = 1 to 10 do
    ignore (Sibyl_risk.Kill_switch.record_error ks
      : Sibyl_risk.Kill_switch.event option)
  done;
  let status = Sibyl_risk.Kill_switch.status ks in
  Alcotest.(check string) "2 events"
    "2" (List.Assoc.find_exn status ~equal:String.equal "events_count")

(* ── Test 19: Snapshot/restore roundtrip ─────── *)

let test_snapshot_restore_roundtrip () =
  let ks = default_ks ~equity:10_000_00 () in
  ignore (Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:11_000_00
    : Sibyl_risk.Kill_switch.event option);
  for _ = 1 to 3 do
    ignore (Sibyl_risk.Kill_switch.record_error ks
      : Sibyl_risk.Kill_switch.event option)
  done;
  let snapshot = Sibyl_risk.Kill_switch.snapshot_state ks in
  (* Create new ks and restore *)
  let ks2 = default_ks ~equity:5_000_00 () in
  Sibyl_risk.Kill_switch.restore_state ks2 snapshot;
  let s1 = Sibyl_risk.Kill_switch.status ks in
  let s2 = Sibyl_risk.Kill_switch.status ks2 in
  Alcotest.(check string) "peak matches"
    (List.Assoc.find_exn s1 ~equal:String.equal "peak_equity_cents")
    (List.Assoc.find_exn s2 ~equal:String.equal "peak_equity_cents");
  Alcotest.(check string) "current matches"
    (List.Assoc.find_exn s1 ~equal:String.equal "current_equity_cents")
    (List.Assoc.find_exn s2 ~equal:String.equal "current_equity_cents");
  Alcotest.(check string) "errors match"
    (List.Assoc.find_exn s1 ~equal:String.equal "consecutive_errors")
    (List.Assoc.find_exn s2 ~equal:String.equal "consecutive_errors")

(* ── Test 20: Snapshot/restore triggered ─────── *)

let test_snapshot_restore_triggered () =
  let ks = default_ks ~equity:10_000_00 () in
  Sibyl_risk.Kill_switch.trip ks ~reason:"test halt";
  let snapshot = Sibyl_risk.Kill_switch.snapshot_state ks in
  let ks2 = default_ks () in
  Sibyl_risk.Kill_switch.restore_state ks2 snapshot;
  Alcotest.(check bool) "restored killed" true
    (Sibyl_risk.Kill_switch.is_killed ks2);
  Alcotest.(check (option string)) "restored reason"
    (Some "test halt") (Sibyl_risk.Kill_switch.reason ks2)

(* ── Test 21: Restore empty JSON ─────────────── *)

let test_restore_empty_json () =
  let ks = default_ks () in
  Sibyl_risk.Kill_switch.restore_state ks (`Assoc []);
  Alcotest.(check bool) "still alive" false (Sibyl_risk.Kill_switch.is_killed ks);
  (* Also test non-object JSON *)
  Sibyl_risk.Kill_switch.restore_state ks `Null;
  Alcotest.(check bool) "still alive" false (Sibyl_risk.Kill_switch.is_killed ks)

(* ── Test 22: Status keys ────────────────────── *)

let test_status_keys () =
  let ks = default_ks () in
  let status = Sibyl_risk.Kill_switch.status ks in
  let expected_keys =
    [ "killed"; "reason"; "peak_equity_cents"; "current_equity_cents"
    ; "day_start_equity_cents"; "current_day"; "consecutive_errors"; "events_count" ]
  in
  List.iter expected_keys ~f:(fun key ->
    Alcotest.(check bool) (sprintf "has key %s" key) true
      (List.exists status ~f:(fun (k, _) -> String.equal k key)))

(* ── Test 23: Zero equity guard ──────────────── *)

let test_zero_equity_guard () =
  let ks = default_ks ~equity:0 () in
  (* Should not crash on div-by-zero *)
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:0 in
  Alcotest.(check bool) "no trigger" true (Option.is_none result);
  Alcotest.(check bool) "not killed" false (Sibyl_risk.Kill_switch.is_killed ks)

(* ── Test 24: Custom config ──────────────────── *)

let test_custom_config () =
  let config : Sibyl_risk.Kill_switch.config =
    { max_daily_loss_pct = 0.05    (* 5% *)
    ; max_drawdown_pct = 0.10      (* 10% *)
    ; max_consecutive_errors = 3
    }
  in
  let ks = custom_ks ~equity:10_000_00 ~config () in
  (* 6% loss triggers with 5% threshold *)
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:9_400_00 in
  Alcotest.(check bool) "triggered at 6%" true (Option.is_some result)

(* ── Test 25: Daily PnL percentage correct ───── *)

let test_daily_pnl_pct () =
  let config : Sibyl_risk.Kill_switch.config =
    { max_daily_loss_pct = 0.05
    ; max_drawdown_pct = 0.50
    ; max_consecutive_errors = 100
    }
  in
  let ks = custom_ks ~equity:10_000_00 ~config () in
  (* 4% loss — should NOT trigger with 5% threshold *)
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:9_600_00 in
  Alcotest.(check bool) "4% no trigger" true (Option.is_none result);
  (* 5.1% loss — should trigger *)
  let result = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:9_490_00 in
  Alcotest.(check bool) "5.1% triggers" true (Option.is_some result)

(* ── Insufficient-funds exemption (mirrors trader.ml's decision) ──
   Only trader.ml's MAIN EXECUTION LOOP (site 1) applies the exemption:
     if Exchange_error.is_insufficient_funds e then (skip, no record)
     else record_error kill_switch
   This is the SAME decision, exercised directly against the kill switch so
   the contrast (exempt vs. genuine fault) is unambiguous.

   The shutdown-flatten path (site 2) does NOT apply this exemption — it was
   reverted by FIX 2 (panel review): at shutdown the kill switch is moot
   (already stopping), so exempting there prevented no book-halt while
   silently swallowing a failed flatten. See
   [apply_site2_shutdown_decision]/[test_site2_shutdown_flatten_no_exemption]
   below for the contrasting site-2 behavior. *)

let apply_trader_error_decision ks err =
  if Sibyl_exchange.Exchange_error.is_insufficient_funds err then
    None (* skipped: not counted as a fault, mirrors trader.ml site 1 only *)
  else
    Sibyl_risk.Kill_switch.record_error ks

(* ── Test 26: 15 insufficient-funds errors do NOT trip the switch ───── *)

let test_insufficient_funds_does_not_trip () =
  let ks = default_ks () in
  let err = "[AUTH_FAILED] Alpaca 403: insufficient buying power for this order" in
  for _ = 1 to 15 do
    ignore (apply_trader_error_decision ks err : Sibyl_risk.Kill_switch.event option)
  done;
  Alcotest.(check bool) "not killed after 15 insufficient-funds errors" false
    (Sibyl_risk.Kill_switch.is_killed ks);
  let status = Sibyl_risk.Kill_switch.status ks in
  Alcotest.(check string) "consecutive_errors stayed at 0"
    "0" (List.Assoc.find_exn status ~equal:String.equal "consecutive_errors")

(* ── Test 27: 15 genuine-fault errors DO trip the switch (contrast) ─── *)

let test_genuine_faults_do_trip () =
  let ks = default_ks () in
  let genuine_errors =
    [ "[RETRIABLE] Timeout: public/get_order_book (id=42)"
    ; "[AUTH_FAILED] Not authenticated"
    ; "[FATAL] invalid request"
    ; "[RETRIABLE] Not connected"
    ]
  in
  for i = 1 to 15 do
    let err = List.nth_exn genuine_errors (i % List.length genuine_errors) in
    ignore (apply_trader_error_decision ks err : Sibyl_risk.Kill_switch.event option)
  done;
  Alcotest.(check bool) "killed after 15 genuine faults" true
    (Sibyl_risk.Kill_switch.is_killed ks);
  let status = Sibyl_risk.Kill_switch.status ks in
  let consecutive =
    Int.of_string (List.Assoc.find_exn status ~equal:String.equal "consecutive_errors")
  in
  Alcotest.(check bool) "consecutive_errors >= max_consecutive_errors (10)" true
    (consecutive >= 10)

(* ── Test 28: mixed stream — funds errors interleaved with genuine faults
   still trips on the 10th genuine fault, proving the exemption doesn't
   dilute the counter for the OTHER direction either (no reset-on-skip). ── *)

let test_mixed_stream_trips_on_genuine_count () =
  let ks = default_ks () in
  (* Post-FIX-1 tightening, the exempt phrase must contain "buying power" —
     a bare "insufficient funds" (no "buying power") is a genuine fault now. *)
  let funds_err = "Order rejected: insufficient buying power available" in
  let genuine_err = "[RETRIABLE] Timeout" in
  (* Interleave: funds, genuine, funds, genuine, ... funds errors must not
     advance (or reset) the fault counter. *)
  for _ = 1 to 9 do
    ignore (apply_trader_error_decision ks funds_err : Sibyl_risk.Kill_switch.event option);
    ignore (apply_trader_error_decision ks genuine_err : Sibyl_risk.Kill_switch.event option)
  done;
  Alcotest.(check bool) "not killed at 9 genuine faults" false
    (Sibyl_risk.Kill_switch.is_killed ks);
  ignore (apply_trader_error_decision ks funds_err : Sibyl_risk.Kill_switch.event option);
  let result = apply_trader_error_decision ks genuine_err in
  Alcotest.(check bool) "10th genuine fault trips" true (Option.is_some result);
  Alcotest.(check bool) "killed" true (Sibyl_risk.Kill_switch.is_killed ks)

(* ── Site-2 (shutdown-flatten) reverted decision — NO exemption ──
   FIX 2 (panel review) reverted the shutdown-flatten path in trader.ml to
   [record_error] unconditionally, regardless of [is_insufficient_funds]:
   at shutdown the kill switch tripping is moot (already stopping), so the
   exemption prevented no book-halt while silently swallowing a failed
   flatten. Mirrored here as a plain [record_error] call — site 2 no longer
   branches on the exchange error at all. *)

let apply_site2_shutdown_decision ks err =
  ignore (err : string);
  Sibyl_risk.Kill_switch.record_error ks

(* ── Test 29: shutdown-flatten records EVERY error, even insufficient-funds ── *)

let test_site2_shutdown_flatten_no_exemption () =
  let ks = default_ks () in
  let err = "[AUTH_FAILED] Alpaca 403: insufficient buying power for this order" in
  for _ = 1 to 9 do
    ignore (apply_site2_shutdown_decision ks err : Sibyl_risk.Kill_switch.event option)
  done;
  Alcotest.(check bool) "not yet killed at 9" false (Sibyl_risk.Kill_switch.is_killed ks);
  let result = apply_site2_shutdown_decision ks err in
  Alcotest.(check bool) "10th insufficient-funds-looking error still trips at shutdown" true
    (Option.is_some result);
  Alcotest.(check bool) "killed" true (Sibyl_risk.Kill_switch.is_killed ks)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "kill_switch"
    [ ( "create"
      , [ Alcotest.test_case "defaults" `Quick test_create_defaults
        ; Alcotest.test_case "simple_compat" `Quick test_create_simple_compat
        ] )
    ; ( "manual"
      , [ Alcotest.test_case "trip" `Quick test_manual_trip
        ; Alcotest.test_case "reset" `Quick test_reset
        ; Alcotest.test_case "check_ok" `Quick test_check_ok
        ; Alcotest.test_case "check_killed" `Quick test_check_killed
        ] )
    ; ( "daily_loss"
      , [ Alcotest.test_case "triggers" `Quick test_daily_loss_triggers
        ; Alcotest.test_case "within_threshold" `Quick test_daily_loss_within_threshold
        ; Alcotest.test_case "pnl_pct" `Quick test_daily_pnl_pct
        ; Alcotest.test_case "zero_equity_ignored" `Quick test_zero_equity_ignored
        ] )
    ; ( "drawdown"
      , [ Alcotest.test_case "triggers" `Quick test_drawdown_triggers
        ; Alcotest.test_case "within_threshold" `Quick test_drawdown_within_threshold
        ; Alcotest.test_case "peak_updates" `Quick test_peak_updates
        ] )
    ; ( "errors"
      , [ Alcotest.test_case "consecutive" `Quick test_consecutive_errors
        ; Alcotest.test_case "reset_on_success" `Quick test_error_reset_on_success
        ; Alcotest.test_case "9_no_trigger" `Quick test_9_errors_no_trigger
        ] )
    ; ( "day_boundary"
      , [ Alcotest.test_case "new_day_resets" `Quick test_new_trading_day_resets ] )
    ; ( "state"
      , [ Alcotest.test_case "no_double" `Quick test_already_triggered_no_double
        ; Alcotest.test_case "event_recorded" `Quick test_event_recorded
        ; Alcotest.test_case "multiple_events" `Quick test_multiple_events_after_reset
        ] )
    ; ( "snapshot"
      , [ Alcotest.test_case "roundtrip" `Quick test_snapshot_restore_roundtrip
        ; Alcotest.test_case "triggered" `Quick test_snapshot_restore_triggered
        ; Alcotest.test_case "empty_json" `Quick test_restore_empty_json
        ] )
    ; ( "edge"
      , [ Alcotest.test_case "status_keys" `Quick test_status_keys
        ; Alcotest.test_case "zero_equity" `Quick test_zero_equity_guard
        ; Alcotest.test_case "custom_config" `Quick test_custom_config
        ] )
    ; ( "insufficient_funds_exemption"
      , [ Alcotest.test_case "exempt_no_trip" `Quick test_insufficient_funds_does_not_trip
        ; Alcotest.test_case "genuine_faults_trip" `Quick test_genuine_faults_do_trip
        ; Alcotest.test_case "mixed_stream" `Quick test_mixed_stream_trips_on_genuine_count
        ] )
    ; ( "site2_shutdown_no_exemption"
      , [ Alcotest.test_case "no_exemption" `Quick test_site2_shutdown_flatten_no_exemption ] )
    ]
