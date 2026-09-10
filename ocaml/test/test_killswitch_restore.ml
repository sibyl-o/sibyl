(** Tests for T3 #4: kill-switch restore-across-restart (sticky trip).

    Unit-tests the pure snapshot/restore roundtrip used by
    [paper_alpaca_command]'s startup hook (see bin/main.ml). The hook itself
    lives in the `main` executable (not a library), so it isn't directly
    callable from here — this exercises the Kill_switch half of the contract
    that the hook wires up: trip -> snapshot -> restore into a fresh switch
    must leave the fresh switch killed (sticky), unlike `paper_command`'s
    reset-on-restore behavior. *)

open! Core

let test_restore_tripped () =
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  Sibyl_risk.Kill_switch.trip ks ~reason:"daily loss";
  let snap = Sibyl_risk.Kill_switch.snapshot_state ks in
  let fresh = Sibyl_risk.Kill_switch.create_simple () in
  Alcotest.(check bool) "fresh not killed" false (Sibyl_risk.Kill_switch.is_killed fresh);
  Sibyl_risk.Kill_switch.restore_state fresh snap;
  Alcotest.(check bool) "restored switch is killed" true (Sibyl_risk.Kill_switch.is_killed fresh);
  Alcotest.(check (option string)) "reason carried over"
    (Some "daily loss") (Sibyl_risk.Kill_switch.reason fresh)

let test_restore_not_tripped_stays_clean () =
  (* A checkpoint saved from a never-tripped switch (e.g. clean shutdown,
     where kill_switch_state is None and the hook never calls restore_state
     at all) must not spuriously kill a fresh switch. This documents the
     "clean restart starts fresh" half of the sticky-trip contract. *)
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  let snap = Sibyl_risk.Kill_switch.snapshot_state ks in
  let fresh = Sibyl_risk.Kill_switch.create_simple () in
  Sibyl_risk.Kill_switch.restore_state fresh snap;
  Alcotest.(check bool) "restored-but-never-tripped stays clean" false
    (Sibyl_risk.Kill_switch.is_killed fresh)

let test_restore_ignores_malformed_json () =
  (* restore_state silently ignores non-object JSON (defensive: a corrupt
     or partial checkpoint must not crash startup). *)
  let fresh = Sibyl_risk.Kill_switch.create_simple () in
  Sibyl_risk.Kill_switch.restore_state fresh (`String "not-an-object");
  Alcotest.(check bool) "malformed json leaves switch unkilled" false
    (Sibyl_risk.Kill_switch.is_killed fresh)


(* ------------------------------------------------------------------ *)
(* Restoring a day key across a BASIS CHANGE.                          *)
(*                                                                     *)
(* The daily-loss day key is now tagged with the basis that produced   *)
(* it ("2026-09-08@KALSHI_ET"). Checkpoints written before this change *)
(* carry a bare "2026-09-08", and a book whose basis is re-declared    *)
(* carries a key tagged with the OLD basis. Both are keys this process *)
(* cannot interpret.                                                   *)
(*                                                                     *)
(* Adopting one anyway is the hazard the tag exists to prevent: the    *)
(* next update_equity compares its freshly-tagged key against the      *)
(* stale one, sees a difference, takes the new-trading-day branch and  *)
(* re-anchors day_start_equity to the current balance. Between 20:00   *)
(* and 24:00 Eastern that is mid-slate, so the deploy itself would     *)
(* cause the very defect it ships to fix -- and silently, because a    *)
(* re-anchored budget looks exactly like a fresh day.                  *)
(*                                                                     *)
(* So an uninterpretable key is DISCARDED in favour of this process's  *)
(* own key, while the restored equity and trip state are kept.         *)
(* ------------------------------------------------------------------ *)

let snapshot_with ~current_day ~day_start_cents ~killed : Yojson.Safe.t =
  `Assoc
    [ "killed", `Bool killed
    ; "reason", (if killed then `String "daily loss" else `Null)
    ; "peak_equity_cents", `Int 1_000_000
    ; "current_equity_cents", `Int 900_000
    ; "day_start_equity_cents", `Int day_start_cents
    ; "current_day", `String current_day
    ; "consecutive_errors", `Int 0
    ; "events", `List []
    ]

let fresh_et () =
  Sibyl_risk.Kill_switch.create ~initial_equity_cents:1_000_000
    ~basis:Sibyl_risk.Civil.Kalshi_et ()

let days_ago n =
  let today = Sibyl_risk.Civil.civil_day Sibyl_risk.Civil.Kalshi_et (Time_float_unix.now ()) in
  Date.to_string (Date.add_days today (-n))
;;

let test_matching_basis_key_is_adopted () =
  let ks = fresh_et () in
  let own = ks.Sibyl_risk.Kill_switch.current_day in
  let stored = "2020-01-02@KALSHI_ET" in
  Alcotest.(check bool) "fixture is not accidentally today's key" false (String.equal own stored);
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with ~current_day:stored ~day_start_cents:950_000 ~killed:false);
  Alcotest.(check string) "a key on this basis is restored verbatim" stored
    ks.Sibyl_risk.Kill_switch.current_day

let test_legacy_untagged_key_is_discarded () =
  (* YESTERDAY, not an ancient date. An untagged key is UTC-derived, so one a day
     behind could still describe the session in progress -- that ambiguity is why
     the anchor is held. Two or more days back is NOT ambiguous and re-anchors
     instead; see the stale_anchor group. *)
  let ks = fresh_et () in
  let own = ks.Sibyl_risk.Kill_switch.current_day in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with ~current_day:(days_ago 1) ~day_start_cents:950_000 ~killed:false);
  Alcotest.(check string) "an untagged pre-migration key is replaced by our own" own
    ks.Sibyl_risk.Kill_switch.current_day;
  Alcotest.(check int) "the restored day-start budget is NOT re-anchored" 950_000
    ks.Sibyl_risk.Kill_switch.day_start_equity_cents

let test_other_basis_key_is_discarded () =
  (* Yesterday, so this stays inside the ambiguous window where today's key is
     adopted. A foreign key two or more days old is re-tagged with its own date
     instead; see the stale_anchor group. *)
  let ks = fresh_et () in
  let own = ks.Sibyl_risk.Kill_switch.current_day in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with
       ~current_day:(days_ago 1 ^ "@INTERNAL_UTC")
       ~day_start_cents:950_000
       ~killed:false);
  Alcotest.(check string) "a key from another basis is replaced by our own" own
    ks.Sibyl_risk.Kill_switch.current_day

let test_a_stale_other_basis_key_keeps_its_date () =
  let ks = fresh_et () in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with
       ~current_day:(days_ago 3 ^ "@INTERNAL_UTC")
       ~day_start_cents:1_000_000
       ~killed:false);
  Alcotest.(check string) "a demonstrably past foreign key is re-tagged, not replaced"
    (days_ago 3 ^ "@KALSHI_ET")
    ks.Sibyl_risk.Kill_switch.current_day

let test_discarding_the_key_does_not_discard_the_trip () =
  (* The tag governs only which DAY we think it is. A tripped switch stays
     tripped across the migration -- losing that would be a stealth un-trip. *)
  let ks = fresh_et () in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with ~current_day:(days_ago 1) ~day_start_cents:950_000 ~killed:true);
  Alcotest.(check bool) "restored trip survives an uninterpretable day key" true
    (Sibyl_risk.Kill_switch.is_killed ks)

let test_the_next_equity_update_does_not_re_anchor () =
  (* The consumer-level check, and the one that matters. Every assertion above
     inspects the field directly; this drives update_equity, which is what
     actually re-anchors the budget. A mutation that adopts the stale key
     passes none of it. *)
  let ks = fresh_et () in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with ~current_day:(days_ago 1) ~day_start_cents:1_000_000 ~killed:false);
  let event = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:960_000 in
  Alcotest.(check int) "day-start still the restored anchor, not the new balance"
    1_000_000 ks.Sibyl_risk.Kill_switch.day_start_equity_cents;
  Alcotest.(check bool) "a 4%% intraday drawdown is measured against the real anchor"
    true (Option.is_none event)


(* ------------------------------------------------------------------ *)
(* Discarding a key must not strand the day-start ANCHOR.              *)
(*                                                                     *)
(* Holding the anchor is right while the discarded key might describe  *)
(* the session still running. It is wrong once a day has demonstrably  *)
(* passed: the book would measure a new day's budget against an old    *)
(* day's equity, and since the daily-loss check runs BEFORE the day    *)
(* reset, a book that lost money before going down trips on its first  *)
(* update -- a false halt whose reason misdescribes its own cause.     *)
(*                                                                     *)
(* An untagged key is UTC-derived, so the event it describes falls on  *)
(* this book's day D, D-1 or D+1. Two or more days behind today is     *)
(* therefore unambiguous, and only then do we roll.                    *)
(* ------------------------------------------------------------------ *)

let restored_with day =
  let ks = fresh_et () in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with ~current_day:day ~day_start_cents:1_000_000 ~killed:false);
  ks
;;

let test_an_untagged_key_two_days_old_keeps_its_date () =
  (* The measured production case: gmk's paper_futures checkpoint carries a bare
     UTC date. A parser that requires the '@' returns None for it, so the
     staleness test would never fire on the only input that reaches it.

     A demonstrably past date is RE-TAGGED, not replaced by today's, so the
     ordinary day roll re-anchors the budget instead of a second mechanism. *)
  let ks = restored_with (days_ago 2) in
  Alcotest.(check string) "the past date is kept and re-tagged"
    (days_ago 2 ^ "@KALSHI_ET")
    ks.Sibyl_risk.Kill_switch.current_day;
  Alcotest.(check int) "and the restored anchor stands until a real update rolls it"
    1_000_000 ks.Sibyl_risk.Kill_switch.day_start_equity_cents

let test_the_ordinary_roll_then_re_anchors_it () =
  let ks = restored_with (days_ago 2) in
  let event = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:990_000 in
  Alcotest.(check bool) "a 1%% move does not trip" true (Option.is_none event);
  Alcotest.(check int) "the roll re-anchored the budget" 990_000
    ks.Sibyl_risk.Kill_switch.day_start_equity_cents

let test_and_the_roll_happens_once_not_on_every_poll () =
  (* Panel round 2, Kimi re-run: delete [t.current_day <- today] from the roll
     branch of [update_equity] and all 117 suites (1,535 tests) stayed green.
     The first update re-anchors either way; no test asked whether the SECOND
     one leaves the anchor alone. With the key never advancing,
     [today <> current_day] holds on every poll, the budget re-anchors to the
     last reported balance, and "loss since day-start" degenerates to "loss
     since the last poll" -- a limit that cannot bind. The test above stops one
     call too early to see it. *)
  let ks = restored_with (days_ago 2) in
  let _ = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:990_000 in
  Alcotest.(check int) "the roll itself" 990_000
    ks.Sibyl_risk.Kill_switch.day_start_equity_cents;
  let _ = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:980_000 in
  Alcotest.(check int) "the second poll must NOT re-anchor: the roll branch re-fired"
    990_000 ks.Sibyl_risk.Kill_switch.day_start_equity_cents;
  Alcotest.(check string) "after a roll the key is TODAY's, or every later poll reads a roll"
    (Sibyl_risk.Civil.day_key Sibyl_risk.Civil.Kalshi_et (Time_float_unix.now ()))
    ks.Sibyl_risk.Kill_switch.current_day

let test_an_untagged_key_from_yesterday_adopts_todays_key () =
  let ks = restored_with (days_ago 1) in
  Alcotest.(check string) "inside the +/-1 ambiguity we take today's key"
    (Sibyl_risk.Civil.day_key Sibyl_risk.Civil.Kalshi_et (Time_float_unix.now ()))
    ks.Sibyl_risk.Kill_switch.current_day;
  Alcotest.(check int) "and hold the anchor" 1_000_000
    ks.Sibyl_risk.Kill_switch.day_start_equity_cents

let test_a_malformed_key_holds_the_anchor () =
  (* No date to reason about means no evidence a day passed. *)
  let ks = restored_with "not-a-day@KALSHI_ET" in
  Alcotest.(check int) "malformed key holds the anchor" 1_000_000
    ks.Sibyl_risk.Kill_switch.day_start_equity_cents;
  Alcotest.(check string) "and its key is refused" (Sibyl_risk.Civil.day_key Sibyl_risk.Civil.Kalshi_et (Time_float_unix.now ()))
    ks.Sibyl_risk.Kill_switch.current_day

let test_an_empty_date_with_a_valid_tag_is_refused () =
  (* "@KALSHI_ET" carries the right tag and no usable date. Accepting it seats a
     key the next comparison reads as a day roll. *)
  let ks = restored_with "@KALSHI_ET" in
  Alcotest.(check string) "a tag with no date is not a day key"
    (Sibyl_risk.Civil.day_key Sibyl_risk.Civil.Kalshi_et (Time_float_unix.now ()))
    ks.Sibyl_risk.Kill_switch.current_day


(* ------------------------------------------------------------------ *)
(* A FUTURE-dated key on this basis must not re-anchor the budget.    *)
(*                                                                     *)
(* Panel review, round 2 (Grok, Kimi): "adopted verbatim" had no      *)
(* upper bound on the date. A checkpoint carrying "2026-09-10@KALSHI_ET" *)
(* from a forward-skewed clock or a hand edit was adopted, and the     *)
(* next update_equity saw today <> current_day, took the day-roll      *)
(* branch INSIDE the live session, and re-anchored day_start_equity to *)
(* the current balance -- the mid-slate re-anchor this whole mechanism *)
(* exists to prevent. The reset script already refused a future key;  *)
(* the restore path did not, in either language.                      *)
(* ------------------------------------------------------------------ *)

let own_key_now () =
  Sibyl_risk.Civil.day_key Sibyl_risk.Civil.Kalshi_et (Time_float_unix.now ())
;;

let test_a_future_key_on_this_basis_is_clamped_to_today () =
  let ks = restored_with (days_ago (-2) ^ "@KALSHI_ET") in
  Alcotest.(check string) "a matching-basis key two days AHEAD is clamped to today's key"
    (own_key_now ())
    ks.Sibyl_risk.Kill_switch.current_day;
  Alcotest.(check int) "and the restored anchor is HELD"
    1_000_000 ks.Sibyl_risk.Kill_switch.day_start_equity_cents

let test_one_day_ahead_is_clamped_too () =
  let ks = restored_with (days_ago (-1) ^ "@KALSHI_ET") in
  Alcotest.(check string) "one day ahead is still ahead"
    (own_key_now ())
    ks.Sibyl_risk.Kill_switch.current_day

let test_the_next_update_does_not_roll_after_the_clamp () =
  (* The consumer-level half. Under "adopted verbatim" this update took the
     day-roll branch and moved the anchor to 990_000. *)
  let ks = restored_with (days_ago (-2) ^ "@KALSHI_ET") in
  let event = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:990_000 in
  Alcotest.(check bool) "a 1%% move does not trip" true (Option.is_none event);
  Alcotest.(check int) "the budget was NOT re-anchored to the current balance"
    1_000_000 ks.Sibyl_risk.Kill_switch.day_start_equity_cents

let test_a_future_foreign_key_holds_the_anchor () =
  (* The staleness diff is signed: a foreign key two days AHEAD is -2, not >= 2,
     so it takes the hold branch rather than being re-tagged as a future key on
     this basis. An abs() on that line would re-tag it and the next update would
     roll. *)
  let ks = restored_with (days_ago (-2) ^ "@INTERNAL_UTC") in
  Alcotest.(check string) "a future foreign key is replaced by today's own key"
    (own_key_now ())
    ks.Sibyl_risk.Kill_switch.current_day;
  let _ = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:990_000 in
  Alcotest.(check int) "and the next update does not roll"
    1_000_000 ks.Sibyl_risk.Kill_switch.day_start_equity_cents

let test_a_future_key_does_not_discard_the_trip () =
  let ks = fresh_et () in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with ~current_day:(days_ago (-2) ^ "@KALSHI_ET") ~day_start_cents:1_000_000 ~killed:true);
  Alcotest.(check bool) "the trip survives the clamp" true (Sibyl_risk.Kill_switch.is_killed ks)

let () =
  Alcotest.run "killswitch_restore"
    [ ( "restore"
      , [ Alcotest.test_case "restore_tripped" `Quick test_restore_tripped
        ; Alcotest.test_case "restore_not_tripped_stays_clean" `Quick
            test_restore_not_tripped_stays_clean
        ; Alcotest.test_case "restore_ignores_malformed_json" `Quick
            test_restore_ignores_malformed_json
        ] )
    ; ( "stale_anchor"
      , [ Alcotest.test_case "untagged two days old keeps its date" `Quick
            test_an_untagged_key_two_days_old_keeps_its_date
        ; Alcotest.test_case "the ordinary roll then re-anchors" `Quick
            test_the_ordinary_roll_then_re_anchors_it
        ; Alcotest.test_case "and the roll happens once, not on every poll" `Quick
            test_and_the_roll_happens_once_not_on_every_poll
        ; Alcotest.test_case "untagged yesterday adopts today's key" `Quick
            test_an_untagged_key_from_yesterday_adopts_todays_key
        ; Alcotest.test_case "malformed key holds the anchor" `Quick
            test_a_malformed_key_holds_the_anchor
        ; Alcotest.test_case "empty date with a valid tag is refused" `Quick
            test_an_empty_date_with_a_valid_tag_is_refused
        ] )
    ; ( "day_basis"
      , [ Alcotest.test_case "matching basis key adopted" `Quick
            test_matching_basis_key_is_adopted
        ; Alcotest.test_case "legacy untagged key discarded" `Quick
            test_legacy_untagged_key_is_discarded
        ; Alcotest.test_case "other-basis key discarded" `Quick
            test_other_basis_key_is_discarded
        ; Alcotest.test_case "stale other-basis key keeps its date" `Quick
            test_a_stale_other_basis_key_keeps_its_date
        ; Alcotest.test_case "trip survives a discarded key" `Quick
            test_discarding_the_key_does_not_discard_the_trip
        ; Alcotest.test_case "next update does not re-anchor" `Quick
            test_the_next_equity_update_does_not_re_anchor
        ] )
    ; ( "future_key"
      , [ Alcotest.test_case "matching-basis key two days ahead is clamped" `Quick
            test_a_future_key_on_this_basis_is_clamped_to_today
        ; Alcotest.test_case "one day ahead is clamped too" `Quick
            test_one_day_ahead_is_clamped_too
        ; Alcotest.test_case "next update does not roll after the clamp" `Quick
            test_the_next_update_does_not_roll_after_the_clamp
        ; Alcotest.test_case "future foreign key holds the anchor" `Quick
            test_a_future_foreign_key_holds_the_anchor
        ; Alcotest.test_case "future key does not discard the trip" `Quick
            test_a_future_key_does_not_discard_the_trip
        ] )
    ]
