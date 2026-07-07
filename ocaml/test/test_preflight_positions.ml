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
    ]
