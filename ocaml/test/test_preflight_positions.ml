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

let () =
  Alcotest.run "preflight_positions"
    [ ( "verdict"
      , [ Alcotest.test_case "empty_ok" `Quick test_empty_ok
        ; Alcotest.test_case "nonempty_trips" `Quick test_nonempty_trips
        ; Alcotest.test_case "override_ok" `Quick test_override_ok
        ] )
    ]
