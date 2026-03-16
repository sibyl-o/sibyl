(** Tests for TWAP and VWAP execution schedulers. *)

open! Core

let default_twap = Sibyl_trading.Algo_execution.default_twap
let default_vwap = Sibyl_trading.Algo_execution.default_vwap

(* ── TWAP Tests ── *)

(* Test 1: Uniform split — 100 / 10 = 10 each *)
let test_twap_uniform () =
  let slices =
    Sibyl_trading.Algo_execution.twap_schedule default_twap ~total_quantity:100
  in
  Alcotest.(check int) "10 slices" 10 (List.length slices);
  List.iter slices ~f:(fun (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
    Alcotest.(check int) "equal slice" 10 s.quantity)

(* Test 2: Remainder distribution — 13 / 5: first 3 get 3, last 2 get 2 *)
let test_twap_remainder () =
  let config = { default_twap with n_steps = 5 } in
  let slices =
    Sibyl_trading.Algo_execution.twap_schedule config ~total_quantity:13
  in
  Alcotest.(check int) "5 slices" 5 (List.length slices);
  let quantities =
    List.map slices ~f:(fun (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
      s.quantity)
  in
  Alcotest.(check (list int)) "distribution" [ 3; 3; 3; 2; 2 ] quantities

(* Test 3: Custom steps — 20 / 4 = 5 each *)
let test_twap_custom_steps () =
  let config = { default_twap with n_steps = 4 } in
  let slices =
    Sibyl_trading.Algo_execution.twap_schedule config ~total_quantity:20
  in
  Alcotest.(check int) "4 slices" 4 (List.length slices);
  List.iter slices ~f:(fun (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
    Alcotest.(check int) "equal slice" 5 s.quantity)

(* Test 4: Zero quantity returns empty *)
let test_twap_zero () =
  let slices =
    Sibyl_trading.Algo_execution.twap_schedule default_twap ~total_quantity:0
  in
  Alcotest.(check int) "empty" 0 (List.length slices)

(* Test 5: Single step — all quantity in one slice *)
let test_twap_single () =
  let config = { default_twap with n_steps = 1 } in
  let slices =
    Sibyl_trading.Algo_execution.twap_schedule config ~total_quantity:42
  in
  Alcotest.(check int) "one slice" 1 (List.length slices);
  let s = List.hd_exn slices in
  Alcotest.(check int) "full quantity" 42 s.quantity;
  Alcotest.(check int) "remaining zero" 0 s.remaining

(* Test 6: Cumulative and remaining fields are correct *)
let test_twap_cumulative_remaining () =
  let slices =
    Sibyl_trading.Algo_execution.twap_schedule default_twap ~total_quantity:100
  in
  let last = List.last_exn slices in
  Alcotest.(check int) "last cumulative" 100 last.cumulative;
  Alcotest.(check int) "last remaining" 0 last.remaining;
  (* Check monotonicity *)
  let _ =
    List.fold slices ~init:0
      ~f:(fun prev (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
        Alcotest.(check bool) "cumulative monotone" true (s.cumulative >= prev);
        s.cumulative)
  in
  ()

(* Test 7: Time fractions are correct *)
let test_twap_time_fractions () =
  let config = { default_twap with n_steps = 4 } in
  let slices =
    Sibyl_trading.Algo_execution.twap_schedule config ~total_quantity:20
  in
  let fractions =
    List.map slices ~f:(fun (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
      s.time_fraction)
  in
  let expected = [ 0.25; 0.5; 0.75; 1.0 ] in
  List.iter2_exn fractions expected ~f:(fun actual exp ->
    Alcotest.(check (float 1e-9)) "time_fraction" exp actual)

(* ── VWAP Tests ── *)

(* Test 8: Proportional split — [1; 2; 1] profile with 100 units *)
let test_vwap_proportional () =
  let slices =
    Sibyl_trading.Algo_execution.vwap_schedule default_vwap ~total_quantity:100
      ~volume_profile:[| 1.0; 2.0; 1.0 |]
  in
  Alcotest.(check int) "3 slices" 3 (List.length slices);
  let quantities =
    List.map slices ~f:(fun (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
      s.quantity)
  in
  (* 25, 50, 25 *)
  Alcotest.(check (list int)) "proportional" [ 25; 50; 25 ] quantities

(* Test 9: VWAP remainder goes to largest fractional residuals *)
let test_vwap_remainder () =
  (* profile [1; 1; 1], total 10: raw=3.33 each, floor=3 each=9, remainder=1
     all residuals equal (0.33), tie-break by index → first gets +1 *)
  let slices =
    Sibyl_trading.Algo_execution.vwap_schedule default_vwap ~total_quantity:10
      ~volume_profile:[| 1.0; 1.0; 1.0 |]
  in
  let total =
    List.fold slices ~init:0
      ~f:(fun acc (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
        acc + s.quantity)
  in
  Alcotest.(check int) "total preserved" 10 total;
  let quantities =
    List.map slices ~f:(fun (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
      s.quantity)
  in
  (* 3.33 each: floor 3, remainder 1, first bucket gets it *)
  Alcotest.(check (list int)) "remainder to first" [ 4; 3; 3 ] quantities

(* Test 10: Single bucket — all quantity *)
let test_vwap_single_bucket () =
  let slices =
    Sibyl_trading.Algo_execution.vwap_schedule default_vwap ~total_quantity:50
      ~volume_profile:[| 1.0 |]
  in
  Alcotest.(check int) "one slice" 1 (List.length slices);
  Alcotest.(check int) "full quantity" 50 (List.hd_exn slices).quantity

(* Test 11: Empty profile returns empty *)
let test_vwap_empty_profile () =
  let slices =
    Sibyl_trading.Algo_execution.vwap_schedule default_vwap ~total_quantity:100
      ~volume_profile:[||]
  in
  Alcotest.(check int) "empty" 0 (List.length slices)

(* Test 12: Zero quantity returns empty *)
let test_vwap_zero_quantity () =
  let slices =
    Sibyl_trading.Algo_execution.vwap_schedule default_vwap ~total_quantity:0
      ~volume_profile:[| 1.0; 2.0 |]
  in
  Alcotest.(check int) "empty" 0 (List.length slices)

(* Test 13: Cumulative and remaining correct *)
let test_vwap_cumulative () =
  let slices =
    Sibyl_trading.Algo_execution.vwap_schedule default_vwap ~total_quantity:60
      ~volume_profile:[| 1.0; 2.0; 3.0 |]
  in
  let last = List.last_exn slices in
  Alcotest.(check int) "last cumulative" 60 last.cumulative;
  Alcotest.(check int) "last remaining" 0 last.remaining

(* Test 14: Unequal weights produce different slice sizes *)
let test_vwap_unequal_weights () =
  (* profile [1; 9], total 100: 10 and 90 *)
  let slices =
    Sibyl_trading.Algo_execution.vwap_schedule default_vwap ~total_quantity:100
      ~volume_profile:[| 1.0; 9.0 |]
  in
  let quantities =
    List.map slices ~f:(fun (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
      s.quantity)
  in
  Alcotest.(check (list int)) "weighted" [ 10; 90 ] quantities

(* Test 15: Small quantity distributes correctly *)
let test_vwap_small_quantity () =
  (* total 2 with 5 buckets: raw [0.4, 0.4, 0.4, 0.4, 0.4], floor all 0,
     remainder 2, top 2 residuals (equal → first 2) get +1 *)
  let slices =
    Sibyl_trading.Algo_execution.vwap_schedule default_vwap ~total_quantity:2
      ~volume_profile:[| 1.0; 1.0; 1.0; 1.0; 1.0 |]
  in
  let total =
    List.fold slices ~init:0
      ~f:(fun acc (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
        acc + s.quantity)
  in
  Alcotest.(check int) "total preserved" 2 total;
  let quantities =
    List.map slices ~f:(fun (s : Sibyl_trading.Almgren_chriss.trade_slice) ->
      s.quantity)
  in
  (* After merging undersized slices and filtering out 0-quantity entries,
     only the two non-zero slices remain *)
  Alcotest.(check (list int)) "sparse" [ 1; 1 ] quantities

(* ── Runner ── *)

let () =
  Alcotest.run
    "algo_execution"
    [ ( "twap"
      , [ Alcotest.test_case "uniform" `Quick test_twap_uniform
        ; Alcotest.test_case "remainder" `Quick test_twap_remainder
        ; Alcotest.test_case "custom_steps" `Quick test_twap_custom_steps
        ; Alcotest.test_case "zero" `Quick test_twap_zero
        ; Alcotest.test_case "single" `Quick test_twap_single
        ; Alcotest.test_case "cumulative_remaining" `Quick test_twap_cumulative_remaining
        ; Alcotest.test_case "time_fractions" `Quick test_twap_time_fractions
        ] )
    ; ( "vwap"
      , [ Alcotest.test_case "proportional" `Quick test_vwap_proportional
        ; Alcotest.test_case "remainder" `Quick test_vwap_remainder
        ; Alcotest.test_case "single_bucket" `Quick test_vwap_single_bucket
        ; Alcotest.test_case "empty_profile" `Quick test_vwap_empty_profile
        ; Alcotest.test_case "zero_quantity" `Quick test_vwap_zero_quantity
        ; Alcotest.test_case "cumulative" `Quick test_vwap_cumulative
        ; Alcotest.test_case "unequal_weights" `Quick test_vwap_unequal_weights
        ; Alcotest.test_case "small_quantity" `Quick test_vwap_small_quantity
        ] )
    ]
