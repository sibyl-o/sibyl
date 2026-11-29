(** Tests for the startup pre-flight position-consistency policy (T3 #5).

    The CSP-wheel strategy ignores exchange positions and flattens on
    shutdown, so a non-empty position set at startup is unaccounted — trading
    on top of it is blind. [Sibyl_trading.Preflight.position_verdict] is the
    pure policy: a non-empty startup position count trips (unless
    overridden). *)

open! Core

let verdict = Sibyl_trading.Preflight.position_verdict

let test_empty_ok () =
  Alcotest.(check bool) "empty -> Ok" true
    (match verdict ~n_positions:0 ~allow_override:false with
     | `Ok -> true
     | _ -> false)

let test_nonempty_trips () =
  Alcotest.(check bool) "nonempty -> Trip" true
    (match verdict ~n_positions:2 ~allow_override:false with
     | `Trip _ -> true
     | _ -> false)

let test_override_ok () =
  Alcotest.(check bool) "nonempty+override -> Ok" true
    (match verdict ~n_positions:2 ~allow_override:true with
     | `Ok -> true
     | _ -> false)

(* [startup_verdict]: asset-class scoping on the SHARED Alpaca paper account.
   The equities sleeve's us_equity holdings must NOT count; the wheel's own
   us_option leftovers MUST; a None/unknown asset_class MUST (fail-closed). *)
let startup_verdict = Sibyl_trading.Preflight.startup_verdict

let is_ok = function `Ok -> true | _ -> false

let trip_reason = function `Trip r -> Some r | `Ok -> None

(* Only the equities sleeve's stock at startup -> scoped out -> count 0 -> Ok. *)
let test_startup_us_equity_only_ok () =
  Alcotest.(check bool) "us_equity only -> Ok" true
    (is_ok
       (startup_verdict
          ~asset_classes:[ Some "us_equity"; Some "us_equity" ]
          ~allow_override:false))

(* A leftover option the wheel should have flattened -> unaccounted -> trips. *)
let test_startup_us_option_trips () =
  Alcotest.(check bool) "us_option -> Trip" true
    (match
       startup_verdict ~asset_classes:[ Some "us_option" ] ~allow_override:false
     with
     | `Trip _ -> true
     | _ -> false)

(* Mixed: 2 us_equity + 1 us_option -> only the option counts (count = 1). *)
let test_startup_mixed_counts_only_option () =
  Alcotest.(check (option string)) "mixed -> Trip with count 1"
    (Some "pre-flight: 1 unaccounted startup positions")
    (trip_reason
       (startup_verdict
          ~asset_classes:[ Some "us_equity"; Some "us_equity"; Some "us_option" ]
          ~allow_override:false))

(* Unclassifiable (asset_class absent) -> fail-closed: still counts / trips. *)
let test_startup_none_trips () =
  Alcotest.(check bool) "None -> Trip (fail-closed)" true
    (match
       startup_verdict ~asset_classes:[ None ] ~allow_override:false
     with
     | `Trip _ -> true
     | _ -> false)

(* Any OTHER explicit class (e.g. crypto) also counts — the policy drops ONLY
   "us_equity"; it must never narrow to an include-only-"us_option" filter. *)
let test_startup_other_class_trips () =
  Alcotest.(check bool) "crypto -> Trip (fail-closed)" true
    (match
       startup_verdict ~asset_classes:[ Some "crypto" ] ~allow_override:false
     with
     | `Trip _ -> true
     | _ -> false)

(* Override still short-circuits the scoped count. *)
let test_startup_override_ok () =
  Alcotest.(check bool) "us_option + override -> Ok" true
    (is_ok
       (startup_verdict
          ~asset_classes:[ Some "us_option" ] ~allow_override:true))

(* [manages_asset_class] / [flattenable_asset_class]: the two deliberately
   asymmetric predicates behind [startup_verdict] and the shutdown flatten
   (issue #1545 — the 2026-07-29 flatten scoping incident). *)
let manages_asset_class = Sibyl_trading.Preflight.manages_asset_class
let flattenable_asset_class = Sibyl_trading.Preflight.flattenable_asset_class

let test_manages_us_equity_false () =
  Alcotest.(check bool) "us_equity -> not managed" false
    (manages_asset_class (Some "us_equity"))

let test_manages_us_option_true () =
  Alcotest.(check bool) "us_option -> managed" true
    (manages_asset_class (Some "us_option"))

let test_manages_crypto_true () =
  Alcotest.(check bool) "crypto -> managed" true
    (manages_asset_class (Some "crypto"))

let test_manages_none_true () =
  Alcotest.(check bool) "None -> managed (fail-closed)" true
    (manages_asset_class None)

let test_flattenable_us_option_true () =
  Alcotest.(check bool) "us_option -> flattenable" true
    (flattenable_asset_class (Some "us_option"))

let test_flattenable_us_equity_false () =
  Alcotest.(check bool) "us_equity -> not flattenable" false
    (flattenable_asset_class (Some "us_equity"))

let test_flattenable_crypto_false () =
  Alcotest.(check bool) "crypto -> not flattenable" false
    (flattenable_asset_class (Some "crypto"))

let test_flattenable_none_false () =
  Alcotest.(check bool) "None -> not flattenable (fail-closed)" false
    (flattenable_asset_class None)

(* Adversarial class-string corpus: pins the STRICT-equality, fail-closed
   behavior of [flattenable_asset_class] against future class-string drift.
   None of these are normalized to "us_option" (no case-folding, no
   whitespace trimming, no prefix/suffix matching) — a class-string change on
   the Alpaca side must strand the position (and now log it, per the
   flatten_scope event) rather than silently widening the liquidation set.
   This test documents the strictness; it does not ask for it to be
   relaxed. *)
let test_flattenable_adversarial_false () =
  let adversarial =
    [ ""
    ; "US_OPTION"
    ; " us_option"
    ; "us_option "
    ; "us_options"
    ; "option"
    ; "us_equity_option"
    ]
  in
  List.iter adversarial ~f:(fun ac ->
    Alcotest.(check bool)
      (sprintf "%S -> not flattenable" ac)
      false (flattenable_asset_class (Some ac)))

(* The invariant: flattenable => managed. The flatten can never touch
   anything the startup guard considers not-ours. *)
let test_flattenable_implies_managed () =
  let classes = [ Some "us_option"; Some "us_equity"; Some "crypto"; None ] in
  List.iter classes ~f:(fun ac ->
    if flattenable_asset_class ac then
      Alcotest.(check bool)
        (sprintf "flattenable(%s) -> managed"
           (Option.value ac ~default:"None"))
        true (manages_asset_class ac))

(* ------------------------------------------------------------------ *)
(* Clearing a latch that has outlived its cause (#1848 / #1545 item 5). *)
(*                                                                      *)
(* Fixtures are the REAL artefacts, not invented ones:                  *)
(*                                                                      *)
(*  - the checkpoint JSON below is the verbatim kill_switch_state read  *)
(*    from gmk's data/dx_paper_alpaca_checkpoint.json on 2026-09-12;    *)
(*  - "us_option"/"us_equity" are the broker-native asset_class strings *)
(*    Alpaca returns on /v2/positions;                                  *)
(*  - the Unavailable string is the tagged-error shape the startup      *)
(*    fetch produces when data.alpaca.markets is unreachable.           *)
(*                                                                      *)
(* The account behind that checkpoint reported 0 positions from         *)
(* 2026-08-03 (an operator's buy-to-close filled) through 2026-09-12,   *)
(* while the engine restored this trip on all 8 restarts in between.    *)
(* ------------------------------------------------------------------ *)

let is_startup_position_trip = Sibyl_trading.Preflight.is_startup_position_trip
let stale_latch_decision = Sibyl_trading.Preflight.stale_latch_decision

(* Verbatim from gmk, 2026-09-12. The reason that latched the book. *)
let gmk_trip_reason = "pre-flight: 2 unaccounted startup positions"

let gmk_kill_switch_state_json =
  {|{"killed": true, "reason": "pre-flight: 2 unaccounted startup positions",
     "peak_equity_cents": 9776484, "current_equity_cents": 9776484,
     "day_start_equity_cents": 9776484, "current_day": "2026-08-01@NYSE_SESSION",
     "consecutive_errors": 0,
     "events": [{"reason": "pre-flight: 2 unaccounted startup positions",
                 "trigger_value": 0.0, "threshold": 0.0,
                 "equity_at_trigger_cents": 9776484,
                 "peak_equity_cents": 9776484,
                 "triggered_at": "2026-08-01T15:32:54.070133157Z"}]}|}

let decision_tag = function `Clear _ -> "Clear" | `Hold _ -> "Hold"
let decision_text = function `Clear r -> r | `Hold r -> r

(* --- is_startup_position_trip: only this module's own message --- *)

(* Round-trip: every reason [position_verdict] can mint must be recognised.
   This is the property that stops the message and its matcher drifting
   apart — reword one without the other and every latch becomes permanent
   again. *)
let test_trip_reason_roundtrips () =
  List.iter [ 1; 2; 3; 9; 10; 42; 999; 1_000_000 ] ~f:(fun n ->
    match verdict ~n_positions:n ~allow_override:false with
    | `Trip reason ->
      Alcotest.(check bool)
        (sprintf "minted %S is recognised" reason)
        true (is_startup_position_trip reason)
    | `Ok -> Alcotest.fail (sprintf "n_positions:%d should have tripped" n))

(* The live reason string from gmk is recognised. The round-trip above proves
   the format matches itself; this proves THAT format is what is actually
   sitting in the deployed checkpoint. *)
let test_gmk_reason_recognised () =
  Alcotest.(check bool) "gmk checkpoint reason recognised" true
    (is_startup_position_trip gmk_trip_reason)

(* Every OTHER kill-switch reason the engine can mint must be unrecognised —
   those latches are not the pre-flight's to clear. Formats copied from
   Kill_switch (daily loss / drawdown / consecutive errors). *)
let test_other_trip_reasons_not_recognised () =
  let others =
    [ "daily loss 3.20% exceeds 2.00% limit"
    ; "drawdown 12.00% exceeds 10.00% limit"
    ; "3 consecutive errors"
    ; "Kill switch tripped"
    ; "user shutdown"
    ; ""
    ]
  in
  List.iter others ~f:(fun r ->
    Alcotest.(check bool) (sprintf "%S not recognised" r) false
      (is_startup_position_trip r))

(* Near-misses. The count must be a real digit run bracketed by BOTH
   literals. The empty-count case is the one that matters structurally: the
   prefix ends with the same space the suffix starts with, so
   "pre-flight: unaccounted startup positions" satisfies is_prefix AND
   is_suffix as a 41-char string against a 12+30 budget — the overlap the
   length guard exists to reject (without it, the slice raises). *)
let test_near_miss_reasons_not_recognised () =
  let near_misses =
    [ "pre-flight: unaccounted startup positions"          (* no count, overlapping *)
    ; "pre-flight:  unaccounted startup positions"         (* blank count *)
    ; "pre-flight: two unaccounted startup positions"      (* word, not digits *)
    ; "pre-flight: -1 unaccounted startup positions"       (* sign is not a digit *)
    ; "pre-flight: 2 unaccounted startup position"         (* suffix typo *)
    ; "pre-flight: 2 unaccounted startup positions!"       (* trailing junk *)
    ; "PRE-FLIGHT: 2 unaccounted startup positions"        (* case *)
    ; "stale: pre-flight: 2 unaccounted startup positions" (* prefixed *)
    ; "pre-flight: "
    ; " unaccounted startup positions"
      (* Shapes a DIGIT-RUN test would wave through but [sprintf "%d"] can
         never mint: a zero count (n<=0 returns `Ok, so it never trips),
         leading zeros (%d does not pad), '_' separators (Core's Int.of_string
         accepts them, which is why the digit test runs first), and a run too
         long for an int. *)
    ; "pre-flight: 0 unaccounted startup positions"
    ; "pre-flight: 00 unaccounted startup positions"
    ; "pre-flight: 02 unaccounted startup positions"
    ; "pre-flight: 007 unaccounted startup positions"
    ; "pre-flight: 1_0 unaccounted startup positions"
    ; "pre-flight: 99999999999999999999999999 unaccounted startup positions"
    ]
  in
  List.iter near_misses ~f:(fun r ->
    Alcotest.(check bool) (sprintf "%S not recognised" r) false
      (is_startup_position_trip r))

(* --- stale_latch_decision --- *)

(* THE bug. gmk's latch + the account Alpaca actually reports today. *)
let test_clears_gmk_latch_on_empty_account () =
  Alcotest.(check string) "gmk latch on an empty account -> Clear" "Clear"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:(`Verified [])))

(* The wheel shares the Alpaca account with the Python equities sleeve, whose
   holdings are scoped out of the count. Their presence must not keep the
   wheel dead. *)
let test_clears_with_only_equities_sleeve_stock () =
  Alcotest.(check string) "only us_equity present -> Clear" "Clear"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:(`Verified [ Some "us_equity"; Some "us_equity" ])))

(* The latch's own condition still holds -> it must stand. *)
let test_holds_when_option_still_open () =
  let d =
    stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
      ~positions:(`Verified [ Some "us_option" ])
  in
  Alcotest.(check string) "leftover us_option -> Hold" "Hold" (decision_tag d);
  Alcotest.(check bool) "names the surviving count" true
    (String.is_substring (decision_text d)
       ~substring:"pre-flight: 1 unaccounted startup positions")

(* MIXED: the equities sleeve's stock alongside one of our own options. The
   option must still hold the latch. Without this case a mutation that looks at
   only the FIRST class (e.g. [List.take asset_classes 1]) survives every other
   test here — they are all singletons or uniform lists. *)
let test_holds_on_mixed_equity_and_option () =
  List.iter
    [ [ Some "us_equity"; Some "us_option" ]
    ; [ Some "us_option"; Some "us_equity" ]
    ; [ Some "us_equity"; Some "us_equity"; Some "us_option" ]
    ; [ Some "us_equity"; None ]
    ]
    ~f:(fun asset_classes ->
      Alcotest.(check string)
        "mixed with one managed position -> Hold" "Hold"
        (decision_tag
           (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
              ~positions:(`Verified asset_classes))))

(* Fail-closed on an unclassifiable position, exactly as the trip side is. *)
let test_holds_on_unknown_asset_class () =
  Alcotest.(check string) "None asset_class -> Hold" "Hold"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:(`Verified [ None ])))

(* THE safety case. A failed broker read is not an empty account. The caller
   coerces a failed read to [] for the TRIP side (fail-open, unchanged), and
   that coercion must never be able to clear a latch. *)
let test_holds_when_position_read_failed () =
  let d =
    stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
      ~positions:
        (`Unavailable
          "[RETRIABLE] Max retries (3) exceeded for data.alpaca.markets")
  in
  Alcotest.(check string) "failed read -> Hold" "Hold" (decision_tag d);
  Alcotest.(check bool) "says the read failed" true
    (String.is_substring (decision_text d) ~substring:"FAILED")

(* Only the tripper clears its own latch: a risk trip on a clean account is
   NOT the pre-flight's to erase. This is the "clears itself on a condition
   nobody checked" failure mode, and it is the one that would lose money. *)
let test_holds_foreign_trip_reasons_on_a_clean_account () =
  List.iter
    [ "drawdown 12.00% exceeds 10.00% limit"
    ; "daily loss 3.20% exceeds 2.00% limit"
    ; "3 consecutive errors"
    ]
    ~f:(fun reason ->
      Alcotest.(check string)
        (sprintf "%S on an empty account -> Hold" reason)
        "Hold"
        (decision_tag
           (stale_latch_decision ~restored_reason:(Some reason)
              ~positions:(`Verified []))))

(* Nothing restored -> nothing to clear (and the caller prints nothing). *)
let test_holds_when_no_restored_trip () =
  Alcotest.(check string) "no restored trip -> Hold" "Hold"
    (decision_tag
       (stale_latch_decision ~restored_reason:None ~positions:(`Verified [])))

(* The override must NOT be able to clear a latch. It is unreachable by
   construction (the clear path hard-wires allow_override:false), and this
   pins that: for the SAME positions the overridden verdict is `Ok while the
   latch decision is still `Hold. If anyone threads the flag through, these
   two lines stop disagreeing and this test fails. *)
let test_override_says_ok_but_latch_still_holds () =
  let asset_classes = [ Some "us_option"; Some "us_option" ] in
  Alcotest.(check bool) "override makes the VERDICT Ok" true
    (is_ok (startup_verdict ~asset_classes ~allow_override:true));
  Alcotest.(check string) "but the latch still Holds" "Hold"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:(`Verified asset_classes)))

(* --- through the real checkpoint round-trip --- *)

(* Drives the state machine main.ml wires up: restore the LIVE gmk
   kill_switch_state into a fresh switch, read the restored reason back the
   way the startup hook does, decide, reset. End state: a book that can place
   orders again. *)
let test_gmk_checkpoint_restore_then_clear () =
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  Sibyl_risk.Kill_switch.restore_state ks
    (Yojson.Safe.from_string gmk_kill_switch_state_json);
  Alcotest.(check bool) "restored from gmk checkpoint -> killed" true
    (Sibyl_risk.Kill_switch.is_killed ks);
  let restored_reason =
    if Sibyl_risk.Kill_switch.is_killed ks
    then Sibyl_risk.Kill_switch.reason ks
    else None
  in
  Alcotest.(check (option string)) "reason read back from the checkpoint"
    (Some gmk_trip_reason) restored_reason;
  (match stale_latch_decision ~restored_reason ~positions:(`Verified []) with
   | `Clear _ -> Sibyl_risk.Kill_switch.reset ks
   | `Hold why -> Alcotest.fail (sprintf "expected Clear, got Hold: %s" why));
  Alcotest.(check bool) "book can trade again" false
    (Sibyl_risk.Kill_switch.is_killed ks);
  Alcotest.(check (option string)) "reason cleared" None
    (Sibyl_risk.Kill_switch.reason ks)

(* The mirror: a drawdown trip restored from a checkpoint of the same shape
   survives the same clean-account startup. Without this, "clear the latch"
   would silently mean "clear ANY latch". *)
let test_checkpoint_restore_holds_drawdown_latch () =
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  let drawdown_state =
    Yojson.Safe.from_string
      {|{"killed": true, "reason": "drawdown 12.00% exceeds 10.00% limit",
         "peak_equity_cents": 9776484, "current_equity_cents": 8603305,
         "day_start_equity_cents": 9776484, "consecutive_errors": 0,
         "events": []}|}
  in
  Sibyl_risk.Kill_switch.restore_state ks drawdown_state;
  let restored_reason = Sibyl_risk.Kill_switch.reason ks in
  (match stale_latch_decision ~restored_reason ~positions:(`Verified []) with
   | `Hold _ -> ()
   | `Clear r -> Alcotest.fail (sprintf "drawdown latch was cleared: %s" r));
  Alcotest.(check bool) "drawdown latch survives a clean account" true
    (Sibyl_risk.Kill_switch.is_killed ks)

(* ------------------------------------------------------------------ *)
(* apply_startup_latch: the whole startup sequence against a real       *)
(* Kill_switch. This is the path bin/main.ml runs; it lived in the      *)
(* executable and so was never driven by a test, which left the         *)
(* ORDERING and the argument wiring unchecked.                          *)
(* ------------------------------------------------------------------ *)

let apply_startup_latch = Sibyl_trading.Preflight.apply_startup_latch

let latched_switch_from_gmk_checkpoint () =
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  Sibyl_risk.Kill_switch.restore_state ks
    (Yojson.Safe.from_string gmk_kill_switch_state_json);
  ks

let says lines ~substring =
  List.exists lines ~f:(String.is_substring ~substring)

let check_says lines ~substring =
  Alcotest.(check bool)
    (sprintf "a line contains %S (got: %s)" substring
       (String.concat ~sep:" / " lines))
    true (says lines ~substring)

let check_silent_about lines ~substring =
  Alcotest.(check bool)
    (sprintf "NO line contains %S (got: %s)" substring
       (String.concat ~sep:" / " lines))
    false (says lines ~substring)

(* The gmk state, resolved: latch restored, broker verified empty -> the book
   can place orders again. *)
let test_apply_clears_the_gmk_latch () =
  let ks = latched_switch_from_gmk_checkpoint () in
  let lines =
    apply_startup_latch ~kill_switch:ks ~positions:(`Verified [])
      ~allow_override:false
  in
  check_says lines ~substring:"latch CLEARED";
  Alcotest.(check bool) "book can trade again" false
    (Sibyl_risk.Kill_switch.is_killed ks);
  (* A FULL clear, not just the kill bit. Asserting only [is_killed] lets a
     partial reset (flip [killed], keep [reason]) through, and the stale reason
     would then ride the next checkpoint and every status dump. *)
  Alcotest.(check (option string)) "reason cleared too" None
    (Sibyl_risk.Kill_switch.reason ks)

(* THE fail-open case, end to end. The caller coerces a failed read to [] for
   the trip verdict; if that same [] ever reached the clear path, this latch
   would be erased on nothing more than an Alpaca outage. *)
let test_apply_failed_read_reports_and_holds () =
  let ks = latched_switch_from_gmk_checkpoint () in
  let lines =
    apply_startup_latch ~kill_switch:ks
      ~positions:
        (`Unavailable
          "[RETRIABLE] Max retries (3) exceeded for data.alpaca.markets")
      ~allow_override:false
  in
  check_says lines ~substring:"position read FAILED";
  check_says lines ~substring:"latch HELD";
  check_silent_about lines ~substring:"latch CLEARED";
  Alcotest.(check bool) "latch survives an unreadable broker" true
    (Sibyl_risk.Kill_switch.is_killed ks);
  (* And the guard still fails OPEN rather than tripping on the empty read —
     the pre-existing behaviour this change deliberately does not alter. *)
  check_silent_about lines ~substring:"HALTED —"

(* ORDERING. The restored reason must be read BEFORE the trip. Read it after
   and a latch set by THIS boot looks inherited, so a first-ever trip would
   narrate itself as a held latch. *)
let test_apply_fresh_trip_is_not_narrated_as_inherited () =
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  let lines =
    apply_startup_latch ~kill_switch:ks
      ~positions:(`Verified [ Some "us_option"; Some "us_option" ])
      ~allow_override:false
  in
  check_says lines ~substring:"HALTED — pre-flight: 2 unaccounted startup positions";
  check_silent_about lines ~substring:"latch HELD";
  check_silent_about lines ~substring:"latch CLEARED";
  Alcotest.(check bool) "fresh trip halts the book" true
    (Sibyl_risk.Kill_switch.is_killed ks)

(* A risk latch is not the pre-flight's to clear, even on a spotless account. *)
let test_apply_holds_a_drawdown_latch () =
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  Sibyl_risk.Kill_switch.trip ks ~reason:"drawdown 12.00% exceeds 10.00% limit";
  let lines =
    apply_startup_latch ~kill_switch:ks ~positions:(`Verified [])
      ~allow_override:false
  in
  check_says lines ~substring:"latch HELD";
  check_silent_about lines ~substring:"latch CLEARED";
  Alcotest.(check bool) "drawdown latch survives" true
    (Sibyl_risk.Kill_switch.is_killed ks)

(* The override suppresses the TRIP (its documented job) but must not clear an
   inherited latch: the positions it is overriding are still there. *)
let test_apply_override_suppresses_trip_but_not_the_latch () =
  let ks = latched_switch_from_gmk_checkpoint () in
  let lines =
    apply_startup_latch ~kill_switch:ks
      ~positions:(`Verified [ Some "us_option" ])
      ~allow_override:true
  in
  check_silent_about lines ~substring:"HALTED —";
  check_silent_about lines ~substring:"latch CLEARED";
  check_says lines ~substring:"latch HELD";
  Alcotest.(check bool) "latch survives the override" true
    (Sibyl_risk.Kill_switch.is_killed ks)

(* A clean boot on a clean account says nothing and stays tradeable — the
   no-op case must not acquire a voice. *)
let test_apply_clean_boot_is_silent () =
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  let lines =
    apply_startup_latch ~kill_switch:ks ~positions:(`Verified [])
      ~allow_override:false
  in
  Alcotest.(check int) "no operator lines" 0 (List.length lines);
  Alcotest.(check bool) "not killed" false (Sibyl_risk.Kill_switch.is_killed ks)

(* Line ORDER, not just presence. Every other assertion here is a substring
   search over the whole list, so a reordering of the three blocks would pass
   them all while the operator banner reads back-to-front. *)
let test_apply_line_order_is_read_then_trip_then_latch () =
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  Sibyl_risk.Kill_switch.trip ks ~reason:"drawdown 12.00% exceeds 10.00% limit";
  let lines =
    apply_startup_latch ~kill_switch:ks
      ~positions:(`Unavailable "[RETRIABLE] boom") ~allow_override:false
  in
  (* A failed read cannot also trip (it contributes an empty class list), so
     the reachable two-line ordering is read-then-latch. *)
  Alcotest.(check (list string)) "read line precedes the latch line"
    [ "position read FAILED"; "latch HELD" ]
    (List.map lines ~f:(fun l ->
       if String.is_prefix l ~prefix:"position read FAILED" then "position read FAILED"
       else if String.is_prefix l ~prefix:"latch HELD" then "latch HELD"
       else l))

(* The equities sleeve's stock on the shared account neither trips nor blocks
   the clear. *)
let test_apply_clears_alongside_equities_sleeve_stock () =
  let ks = latched_switch_from_gmk_checkpoint () in
  let lines =
    apply_startup_latch ~kill_switch:ks
      ~positions:(`Verified [ Some "us_equity"; Some "us_equity" ])
      ~allow_override:false
  in
  check_says lines ~substring:"latch CLEARED";
  check_silent_about lines ~substring:"HALTED —";
  Alcotest.(check bool) "book can trade again" false
    (Sibyl_risk.Kill_switch.is_killed ks)

(* ------------------------------------------------------------------ *)
(* evidence_of_position_rows: the Result -> evidence mapping.           *)
(*                                                                      *)
(* This used to live at the bin/main.ml call site, where no test could   *)
(* reach it, and it is the single place the fail-open/fail-closed        *)
(* distinction is physically made. Changing one line there              *)
(* (`Error _ -> `Verified []`) would have cleared latches on any broker  *)
(* outage with the whole suite green.                                    *)
(* ------------------------------------------------------------------ *)

let evidence_of_position_rows = Sibyl_trading.Preflight.evidence_of_position_rows

let evidence_tag = function
  | `Verified _ -> "Verified"
  | `Unavailable _ -> "Unavailable"

(* A failed read is Unavailable — never an empty account. The error TEXT must
   survive too: it is the only thing the operator line can name, and a test
   that checks the tag alone lets it be replaced by a constant. *)
let test_evidence_error_is_unavailable () =
  let err = "[RETRIABLE] Max retries (3) exceeded for paper-api.alpaca.markets" in
  let ev = evidence_of_position_rows (Error err) in
  Alcotest.(check string) "Error -> Unavailable" "Unavailable" (evidence_tag ev);
  Alcotest.(check string) "the broker's own message is carried through" err
    (match ev with `Unavailable e -> e | `Verified _ -> "<verified>");
  (* and it must therefore hold a restored latch *)
  Alcotest.(check string) "and holds the latch" "Hold"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:ev))

(* A genuinely empty account is Verified [] — and clears. *)
let test_evidence_empty_ok_is_verified_empty () =
  let ev = evidence_of_position_rows (Ok ([] : (int option * string option) list)) in
  Alcotest.(check string) "Ok [] -> Verified" "Verified" (evidence_tag ev);
  Alcotest.(check string) "and clears the latch" "Clear"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:ev))

(* THE fold. A row the instrument parser could not build is kept with [None]
   in the first slot, and its asset_class still counts — so an account holding
   an option this engine cannot parse does NOT read as clean. Before the
   lossless row shape, that row was dropped by [List.filter_map] and the
   guard saw an empty list. *)
let test_evidence_keeps_unparseable_rows () =
  let rows : (int option * string option) list =
    [ (None, Some "us_option") ]  (* instrument did not parse *)
  in
  let ev = evidence_of_position_rows (Ok rows) in
  Alcotest.(check string) "kept as Verified" "Verified" (evidence_tag ev);
  Alcotest.(check string) "an unparseable option HOLDS the latch" "Hold"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:ev))

(* Mixed: a parsed equity plus an unparseable option. The option still holds. *)
let test_evidence_mixed_parsed_and_unparseable () =
  let rows : (int option * string option) list =
    [ (Some 1, Some "us_equity"); (None, Some "us_option") ]
  in
  Alcotest.(check string) "one unparseable option -> Hold" "Hold"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:(evidence_of_position_rows (Ok rows))))

(* A row whose asset_class Alpaca omitted entirely is [None] and fail-closed. *)
let test_evidence_missing_asset_class_holds () =
  let rows : (int option * string option) list = [ (None, None) ] in
  Alcotest.(check string) "unclassifiable row -> Hold" "Hold"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:(evidence_of_position_rows (Ok rows))))

(* ------------------------------------------------------------------ *)
(* startup_views: BOTH views of one read, derived together.             *)
(*                                                                      *)
(* The engine used to derive these with two separate matches over the   *)
(* same Result, which is one careless edit away from a broker outage    *)
(* looking like a verified-empty account. These pin that the two views  *)
(* disagree in exactly the intended way.                                *)
(* ------------------------------------------------------------------ *)

let startup_views = Sibyl_trading.Preflight.startup_views

(* THE asymmetry. On a failed read the trading view is [] (fail-open, as it
   always was) and the guard view is Unavailable (fail-closed). If these ever
   agree, the latch clears on an outage. *)
let test_views_disagree_on_a_failed_read () =
  let parsed, evidence =
    startup_views
      (Error "[RETRIABLE] Max retries (3) exceeded"
        : ((int option * string option) list, string) Result.t)
  in
  Alcotest.(check int) "trading view is empty (fail-open)" 0 (List.length parsed);
  Alcotest.(check string) "guard view is Unavailable (fail-closed)" "Unavailable"
    (evidence_tag evidence);
  Alcotest.(check string) "so the latch HOLDS" "Hold"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:evidence))

(* A genuinely empty account: both views agree, and the latch clears. *)
let test_views_agree_on_a_verified_empty_account () =
  let parsed, evidence =
    startup_views (Ok ([] : (int option * string option) list))
  in
  Alcotest.(check int) "nothing to trade" 0 (List.length parsed);
  Alcotest.(check string) "verified" "Verified" (evidence_tag evidence);
  Alcotest.(check string) "latch clears" "Clear"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:evidence))

(* An unparseable row: dropped from the trading view (nothing to act on) but
   KEPT in the guard view, so it still holds the latch. *)
let test_views_split_on_an_unparseable_row () =
  let parsed, evidence =
    startup_views (Ok [ (None, Some "us_option"); (Some 7, Some "us_equity") ])
  in
  Alcotest.(check int) "only the parseable row is tradeable" 1 (List.length parsed);
  Alcotest.(check (list (option string))) "but the guard sees both classes"
    [ Some "us_option"; Some "us_equity" ]
    (match evidence with `Verified acs -> acs | `Unavailable _ -> []);
  Alcotest.(check string) "latch HELD" "Hold"
    (decision_tag
       (stale_latch_decision ~restored_reason:(Some gmk_trip_reason)
          ~positions:evidence))

(* [startup_position_line]: one named line per startup row. The count alone was
   the whole record for 42 days (#1848). *)
let startup_position_line = Sibyl_trading.Preflight.startup_position_line

let test_line_names_a_counted_short_put () =
  let open Sibyl_contract.Instrument in
  let put =
    Option
      { underlying = "AAPL"
      ; strike_cents = 15_000
      ; option_type = Put
      ; style = American
      ; expiry = Date.of_string "2026-12-18"
      ; multiplier = 100
      ; exchange = Alpaca
      }
  in
  Alcotest.(check string) "short put, counted"
    "startup position AAPL-20261218-150-P asset_class=us_option qty=2 side=short (counted)"
    (startup_position_line
       ( Some { instrument = put; quantity = -2; avg_price_cents = 310; unrealized_pnl_cents = 0 }
       , Some "us_option" ))

let test_line_names_uncounted_stock () =
  let open Sibyl_contract.Instrument in
  let stock =
    Future
      { underlying = "MSFT"; expiry = Perpetual; multiplier = 1; tick_size_cents = 1
      ; exchange = Alpaca }
  in
  Alcotest.(check string) "long stock, not counted"
    "startup position MSFT-PERP asset_class=us_equity qty=100 side=long (not counted: us_equity)"
    (startup_position_line
       ( Some { instrument = stock; quantity = 100; avg_price_cents = 41_000; unrealized_pnl_cents = 0 }
       , Some "us_equity" ))

let test_line_shows_an_unparsed_row_as_counted () =
  Alcotest.(check string) "unparsed option, counted"
    "startup position <instrument did not parse> asset_class=us_option qty=? side=? (counted)"
    (startup_position_line (None, Some "us_option"));
  Alcotest.(check string) "no asset class, counted"
    "startup position <instrument did not parse> asset_class=<none> qty=? side=? (counted)"
    (startup_position_line (None, None))

let () =
  Alcotest.run "preflight_positions"
    [ ( "verdict"
      , [ Alcotest.test_case "empty_ok" `Quick test_empty_ok
        ; Alcotest.test_case "nonempty_trips" `Quick test_nonempty_trips
        ; Alcotest.test_case "override_ok" `Quick test_override_ok
        ] )
    ; ( "startup_verdict"
      , [ Alcotest.test_case "us_equity_only_ok" `Quick
            test_startup_us_equity_only_ok
        ; Alcotest.test_case "us_option_trips" `Quick test_startup_us_option_trips
        ; Alcotest.test_case "mixed_counts_only_option" `Quick
            test_startup_mixed_counts_only_option
        ; Alcotest.test_case "none_trips" `Quick test_startup_none_trips
        ; Alcotest.test_case "other_class_trips" `Quick
            test_startup_other_class_trips
        ; Alcotest.test_case "override_ok" `Quick test_startup_override_ok
        ] )
    ; ( "asset_class_predicates"
      , [ Alcotest.test_case "manages_us_equity_false" `Quick
            test_manages_us_equity_false
        ; Alcotest.test_case "manages_us_option_true" `Quick
            test_manages_us_option_true
        ; Alcotest.test_case "manages_crypto_true" `Quick
            test_manages_crypto_true
        ; Alcotest.test_case "manages_none_true" `Quick test_manages_none_true
        ; Alcotest.test_case "flattenable_us_option_true" `Quick
            test_flattenable_us_option_true
        ; Alcotest.test_case "flattenable_us_equity_false" `Quick
            test_flattenable_us_equity_false
        ; Alcotest.test_case "flattenable_crypto_false" `Quick
            test_flattenable_crypto_false
        ; Alcotest.test_case "flattenable_none_false" `Quick
            test_flattenable_none_false
        ; Alcotest.test_case "flattenable_adversarial_false" `Quick
            test_flattenable_adversarial_false
        ; Alcotest.test_case "flattenable_implies_managed" `Quick
            test_flattenable_implies_managed
        ] )
    ; ( "trip_reason_identity"
      , [ Alcotest.test_case "roundtrips" `Quick test_trip_reason_roundtrips
        ; Alcotest.test_case "gmk_reason_recognised" `Quick
            test_gmk_reason_recognised
        ; Alcotest.test_case "other_reasons_not_recognised" `Quick
            test_other_trip_reasons_not_recognised
        ; Alcotest.test_case "near_misses_not_recognised" `Quick
            test_near_miss_reasons_not_recognised
        ] )
    ; ( "stale_latch_decision"
      , [ Alcotest.test_case "clears_gmk_latch_on_empty_account" `Quick
            test_clears_gmk_latch_on_empty_account
        ; Alcotest.test_case "clears_with_only_equities_sleeve_stock" `Quick
            test_clears_with_only_equities_sleeve_stock
        ; Alcotest.test_case "holds_when_option_still_open" `Quick
            test_holds_when_option_still_open
        ; Alcotest.test_case "holds_on_mixed_equity_and_option" `Quick
            test_holds_on_mixed_equity_and_option
        ; Alcotest.test_case "holds_on_unknown_asset_class" `Quick
            test_holds_on_unknown_asset_class
        ; Alcotest.test_case "holds_when_position_read_failed" `Quick
            test_holds_when_position_read_failed
        ; Alcotest.test_case "holds_foreign_trip_reasons" `Quick
            test_holds_foreign_trip_reasons_on_a_clean_account
        ; Alcotest.test_case "holds_when_no_restored_trip" `Quick
            test_holds_when_no_restored_trip
        ; Alcotest.test_case "override_cannot_clear" `Quick
            test_override_says_ok_but_latch_still_holds
        ] )
    ; ( "checkpoint_roundtrip"
      , [ Alcotest.test_case "gmk_restore_then_clear" `Quick
            test_gmk_checkpoint_restore_then_clear
        ; Alcotest.test_case "holds_drawdown_latch" `Quick
            test_checkpoint_restore_holds_drawdown_latch
        ] )
    ; ( "apply_startup_latch"
      , [ Alcotest.test_case "clears_the_gmk_latch" `Quick
            test_apply_clears_the_gmk_latch
        ; Alcotest.test_case "failed_read_reports_and_holds" `Quick
            test_apply_failed_read_reports_and_holds
        ; Alcotest.test_case "fresh_trip_not_narrated_as_inherited" `Quick
            test_apply_fresh_trip_is_not_narrated_as_inherited
        ; Alcotest.test_case "holds_a_drawdown_latch" `Quick
            test_apply_holds_a_drawdown_latch
        ; Alcotest.test_case "override_suppresses_trip_not_latch" `Quick
            test_apply_override_suppresses_trip_but_not_the_latch
        ; Alcotest.test_case "clean_boot_is_silent" `Quick
            test_apply_clean_boot_is_silent
        ; Alcotest.test_case "line_order_read_trip_latch" `Quick
            test_apply_line_order_is_read_then_trip_then_latch
        ; Alcotest.test_case "clears_alongside_equities_stock" `Quick
            test_apply_clears_alongside_equities_sleeve_stock
        ] )
    ; ( "evidence_of_position_rows"
      , [ Alcotest.test_case "error_is_unavailable" `Quick
            test_evidence_error_is_unavailable
        ; Alcotest.test_case "empty_ok_is_verified_empty" `Quick
            test_evidence_empty_ok_is_verified_empty
        ; Alcotest.test_case "keeps_unparseable_rows" `Quick
            test_evidence_keeps_unparseable_rows
        ; Alcotest.test_case "mixed_parsed_and_unparseable" `Quick
            test_evidence_mixed_parsed_and_unparseable
        ; Alcotest.test_case "missing_asset_class_holds" `Quick
            test_evidence_missing_asset_class_holds
        ] )
    ; ( "startup_position_line"
      , [ Alcotest.test_case "counted_short_put" `Quick test_line_names_a_counted_short_put
        ; Alcotest.test_case "uncounted_stock" `Quick test_line_names_uncounted_stock
        ; Alcotest.test_case "unparsed_row_counted" `Quick
            test_line_shows_an_unparsed_row_as_counted
        ] )
    ; ( "startup_views"
      , [ Alcotest.test_case "disagree_on_a_failed_read" `Quick
            test_views_disagree_on_a_failed_read
        ; Alcotest.test_case "agree_on_verified_empty" `Quick
            test_views_agree_on_a_verified_empty_account
        ; Alcotest.test_case "split_on_an_unparseable_row" `Quick
            test_views_split_on_an_unparseable_row
        ] )
    ]
