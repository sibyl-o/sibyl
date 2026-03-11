(** Tests for market maker lambda calibration (Item 5.1). *)

open! Core
module MM = Sibyl_trading.Market_maker

let test_basic_calibration () =
  (* 5 buckets with decreasing fill rates — should recover positive k *)
  let buckets =
    [ { MM.distance_cents = 1.0; fill_count = 100; duration_hours = 1.0 }
    ; { MM.distance_cents = 3.0; fill_count = 60; duration_hours = 1.0 }
    ; { MM.distance_cents = 5.0; fill_count = 35; duration_hours = 1.0 }
    ; { MM.distance_cents = 7.0; fill_count = 20; duration_hours = 1.0 }
    ; { MM.distance_cents = 9.0; fill_count = 12; duration_hours = 1.0 }
    ] in
  match MM.calibrate_intensity buckets with
  | None -> Alcotest.fail "expected Some"
  | Some (a, k) ->
    Alcotest.(check bool) "A > 0" true (Float.(a > 0.0));
    Alcotest.(check bool) "k > 0" true (Float.(k > 0.0))

let test_insufficient_buckets () =
  let buckets =
    [ { MM.distance_cents = 1.0; fill_count = 10; duration_hours = 1.0 }
    ; { MM.distance_cents = 3.0; fill_count = 5; duration_hours = 1.0 }
    ] in
  match MM.calibrate_intensity buckets with
  | None -> ()
  | Some _ -> Alcotest.fail "expected None for < 3 valid buckets"

let test_low_fill_count_filtered () =
  let buckets =
    [ { MM.distance_cents = 1.0; fill_count = 1; duration_hours = 1.0 }  (* filtered: < 2 *)
    ; { MM.distance_cents = 3.0; fill_count = 1; duration_hours = 1.0 }  (* filtered *)
    ; { MM.distance_cents = 5.0; fill_count = 50; duration_hours = 1.0 }
    ; { MM.distance_cents = 7.0; fill_count = 30; duration_hours = 1.0 }
    ; { MM.distance_cents = 9.0; fill_count = 10; duration_hours = 1.0 }
    ] in
  match MM.calibrate_intensity buckets with
  | None -> Alcotest.fail "expected Some (3 valid buckets remain)"
  | Some (_, k) ->
    Alcotest.(check bool) "k > 0" true (Float.(k > 0.0))

let test_increasing_rates_returns_none () =
  (* Rates INCREASE with distance → k < 0 → None *)
  let buckets =
    [ { MM.distance_cents = 1.0; fill_count = 10; duration_hours = 1.0 }
    ; { MM.distance_cents = 3.0; fill_count = 30; duration_hours = 1.0 }
    ; { MM.distance_cents = 5.0; fill_count = 80; duration_hours = 1.0 }
    ] in
  match MM.calibrate_intensity buckets with
  | None -> ()  (* Expected: k would be negative *)
  | Some _ -> Alcotest.fail "expected None for increasing fill rates"

let test_zero_duration_filtered () =
  let buckets =
    [ { MM.distance_cents = 1.0; fill_count = 50; duration_hours = 0.001 }  (* filtered *)
    ; { MM.distance_cents = 3.0; fill_count = 40; duration_hours = 1.0 }
    ; { MM.distance_cents = 5.0; fill_count = 20; duration_hours = 1.0 }
    ; { MM.distance_cents = 7.0; fill_count = 10; duration_hours = 1.0 }
    ] in
  match MM.calibrate_intensity buckets with
  | None -> Alcotest.fail "expected Some (3 valid after filter)"
  | Some (_, k) ->
    Alcotest.(check bool) "k > 0" true (Float.(k > 0.0))

let () =
  Alcotest.run "test_mm_calibration"
    [ ( "calibration"
      , [ Alcotest.test_case "basic_calibration" `Quick test_basic_calibration
        ; Alcotest.test_case "insufficient_buckets" `Quick test_insufficient_buckets
        ; Alcotest.test_case "low_fill_count_filtered" `Quick test_low_fill_count_filtered
        ; Alcotest.test_case "increasing_rates_returns_none" `Quick test_increasing_rates_returns_none
        ; Alcotest.test_case "zero_duration_filtered" `Quick test_zero_duration_filtered
        ] )
    ]
