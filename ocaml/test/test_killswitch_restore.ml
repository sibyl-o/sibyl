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
  let ks = fresh_et () in
  let own = ks.Sibyl_risk.Kill_switch.current_day in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with ~current_day:"2020-01-02" ~day_start_cents:950_000 ~killed:false);
  Alcotest.(check string) "an untagged pre-migration key is replaced by our own" own
    ks.Sibyl_risk.Kill_switch.current_day;
  Alcotest.(check int) "the restored day-start budget is NOT re-anchored" 950_000
    ks.Sibyl_risk.Kill_switch.day_start_equity_cents

let test_other_basis_key_is_discarded () =
  let ks = fresh_et () in
  let own = ks.Sibyl_risk.Kill_switch.current_day in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with ~current_day:"2020-01-02@INTERNAL_UTC" ~day_start_cents:950_000 ~killed:false);
  Alcotest.(check string) "a key from another basis is replaced by our own" own
    ks.Sibyl_risk.Kill_switch.current_day

let test_discarding_the_key_does_not_discard_the_trip () =
  (* The tag governs only which DAY we think it is. A tripped switch stays
     tripped across the migration -- losing that would be a stealth un-trip. *)
  let ks = fresh_et () in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with ~current_day:"2020-01-02" ~day_start_cents:950_000 ~killed:true);
  Alcotest.(check bool) "restored trip survives an uninterpretable day key" true
    (Sibyl_risk.Kill_switch.is_killed ks)

let test_the_next_equity_update_does_not_re_anchor () =
  (* The consumer-level check, and the one that matters. Every assertion above
     inspects the field directly; this drives update_equity, which is what
     actually re-anchors the budget. A mutation that adopts the stale key
     passes none of it. *)
  let ks = fresh_et () in
  Sibyl_risk.Kill_switch.restore_state ks
    (snapshot_with ~current_day:"2020-01-02" ~day_start_cents:1_000_000 ~killed:false);
  let event = Sibyl_risk.Kill_switch.update_equity ks ~current_equity_cents:960_000 in
  Alcotest.(check int) "day-start still the restored anchor, not the new balance"
    1_000_000 ks.Sibyl_risk.Kill_switch.day_start_equity_cents;
  Alcotest.(check bool) "a 4%% intraday drawdown is measured against the real anchor"
    true (Option.is_none event)

let () =
  Alcotest.run "killswitch_restore"
    [ ( "restore"
      , [ Alcotest.test_case "restore_tripped" `Quick test_restore_tripped
        ; Alcotest.test_case "restore_not_tripped_stays_clean" `Quick
            test_restore_not_tripped_stays_clean
        ; Alcotest.test_case "restore_ignores_malformed_json" `Quick
            test_restore_ignores_malformed_json
        ] )
    ; ( "day_basis"
      , [ Alcotest.test_case "matching basis key adopted" `Quick
            test_matching_basis_key_is_adopted
        ; Alcotest.test_case "legacy untagged key discarded" `Quick
            test_legacy_untagged_key_is_discarded
        ; Alcotest.test_case "other-basis key discarded" `Quick
            test_other_basis_key_is_discarded
        ; Alcotest.test_case "trip survives a discarded key" `Quick
            test_discarding_the_key_does_not_discard_the_trip
        ; Alcotest.test_case "next update does not re-anchor" `Quick
            test_the_next_equity_update_does_not_re_anchor
        ] )
    ]
