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

let () =
  Alcotest.run "killswitch_restore"
    [ ( "restore"
      , [ Alcotest.test_case "restore_tripped" `Quick test_restore_tripped
        ; Alcotest.test_case "restore_not_tripped_stays_clean" `Quick
            test_restore_not_tripped_stays_clean
        ; Alcotest.test_case "restore_ignores_malformed_json" `Quick
            test_restore_ignores_malformed_json
        ] )
    ]
