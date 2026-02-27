(** Tests for Almgren-Chriss execution scheduler. *)

open! Core

let default = Sibyl_trading.Almgren_chriss.default_config

(* ── Test 1: TWAP degeneracy ── *)

let test_twap () =
  let config = { default with risk_aversion = 0.0 } in
  let slices = Sibyl_trading.Almgren_chriss.schedule config ~total_quantity:100 ~n_steps:10 () in
  Alcotest.(check int) "10 slices" 10 (List.length slices);
  (* TWAP: each slice should be 10 *)
  List.iter slices ~f:(fun s ->
    Alcotest.(check int) "equal slice" 10 s.quantity)

(* ── Test 2: Total preserved ── *)

let test_total_preserved () =
  let slices = Sibyl_trading.Almgren_chriss.schedule default ~total_quantity:57 () in
  let total = List.fold slices ~init:0 ~f:(fun acc s -> acc + s.quantity) in
  Alcotest.(check int) "total" 57 total

(* ── Test 3: Single step ── *)

let test_single_step () =
  let slices = Sibyl_trading.Almgren_chriss.schedule default ~total_quantity:42 ~n_steps:1 () in
  Alcotest.(check int) "one slice" 1 (List.length slices);
  Alcotest.(check int) "full quantity" 42 (List.hd_exn slices).quantity

(* ── Test 4: Zero quantity ── *)

let test_zero_quantity () =
  let slices = Sibyl_trading.Almgren_chriss.schedule default ~total_quantity:0 () in
  Alcotest.(check int) "empty" 0 (List.length slices)

(* ── Test 5: Expected cost positive ── *)

let test_expected_cost () =
  let cost = Sibyl_trading.Almgren_chriss.expected_cost default ~total_quantity:100 in
  Alcotest.(check bool) "positive" true Float.(cost > 0.0)

(* ── Test 6: Cost variance positive ── *)

let test_cost_variance () =
  let var = Sibyl_trading.Almgren_chriss.cost_variance default ~total_quantity:100 in
  Alcotest.(check bool) "positive" true Float.(var > 0.0)

(* ── Test 7: High risk aversion front-loads ── *)

let test_front_loaded () =
  (* kappa = sqrt(100 * 0.5^2 / 0.1) ~ 15.8: strongly front-loads *)
  let config = { default with risk_aversion = 100.0; volatility = 0.5 } in
  let slices = Sibyl_trading.Almgren_chriss.schedule config ~total_quantity:100 ~n_steps:5 () in
  match slices with
  | first :: _ :: _ :: _ :: last :: [] ->
    Alcotest.(check bool) "first > last" true (first.quantity > last.quantity)
  | _ -> Alcotest.fail "expected 5 slices"

(* ── Test 8: Cumulative monotone ── *)

let test_cumulative_monotone () =
  let slices = Sibyl_trading.Almgren_chriss.schedule default ~total_quantity:100 () in
  let _ = List.fold slices ~init:0 ~f:(fun prev s ->
    Alcotest.(check bool) "monotone" true (s.cumulative >= prev);
    s.cumulative)
  in ()

(* ── Test 9: Last slice remaining = 0 ── *)

let test_last_remaining_zero () =
  let slices = Sibyl_trading.Almgren_chriss.schedule default ~total_quantity:100 () in
  let last = List.last_exn slices in
  Alcotest.(check int) "remaining" 0 last.remaining

(* ── Test 10: Default config values ── *)

let test_defaults () =
  Alcotest.(check (float 1e-10)) "risk_aversion" 1e-6 default.risk_aversion;
  Alcotest.(check (float 0.001)) "temp_impact" 0.1 default.temporary_impact;
  Alcotest.(check int) "n_steps" 10 default.n_steps

(* ── Runner ── *)

let () =
  Alcotest.run
    "almgren_chriss"
    [ ( "schedule"
      , [ Alcotest.test_case "twap" `Quick test_twap
        ; Alcotest.test_case "total_preserved" `Quick test_total_preserved
        ; Alcotest.test_case "single_step" `Quick test_single_step
        ; Alcotest.test_case "zero_quantity" `Quick test_zero_quantity
        ; Alcotest.test_case "front_loaded" `Quick test_front_loaded
        ; Alcotest.test_case "cumulative_monotone" `Quick test_cumulative_monotone
        ; Alcotest.test_case "last_remaining_zero" `Quick test_last_remaining_zero
        ] )
    ; ( "cost"
      , [ Alcotest.test_case "expected_positive" `Quick test_expected_cost
        ; Alcotest.test_case "variance_positive" `Quick test_cost_variance
        ] )
    ; ( "config"
      , [ Alcotest.test_case "defaults" `Quick test_defaults ] )
    ]
