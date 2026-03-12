(** Tests for algebraic contract combinators — payoff composition DSL. *)

open Sibyl_contract.Combinator

(* ── Helpers ─────────────────────────────────── *)

let check_float msg ~tol expected actual =
  if Float.compare (Float.abs (expected -. actual)) tol > 0
  then Alcotest.failf "%s: expected %.6f, got %.6f" msg expected actual

let simple_lookup v _asset = v

(* ── Zero ─────────────────────────────────────── *)

let test_zero_payoff () =
  let c = zero in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "zero payoff" ~tol:1e-10 0.0 payoff

(* ── One ──────────────────────────────────────── *)

let test_one_payoff () =
  let c = one USD in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "one payoff" ~tol:1e-10 1.0 payoff

(* ── Give ─────────────────────────────────────── *)

let test_give_negates () =
  let c = give (one USD) in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "give payoff" ~tol:1e-10 (-1.0) payoff

(* ── And_ ─────────────────────────────────────── *)

let test_and_sums () =
  let c = and_c (one USD) (Scale (Const 2.0, one USD)) in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "and payoff" ~tol:1e-10 3.0 payoff

(* ── Or_ ──────────────────────────────────────── *)

let test_or_takes_max () =
  let c1 = Scale (Const 5.0, one USD) in
  let c2 = Scale (Const 3.0, one USD) in
  let c = or_c c1 c2 in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "or payoff" ~tol:1e-10 5.0 payoff

(* ── Scale ────────────────────────────────────── *)

let test_scale_multiplies () =
  let c = Scale (Const 7.5, one USD) in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "scale payoff" ~tol:1e-10 7.5 payoff

(* ── European Call ────────────────────────────── *)

let test_european_call_itm () =
  let c = european_call ~strike:90.0 ~expiry:1.0 ~asset:"SPY" in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "ITM call payoff" ~tol:1e-10 10.0 payoff

let test_european_call_otm () =
  let c = european_call ~strike:110.0 ~expiry:1.0 ~asset:"SPY" in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "OTM call payoff" ~tol:1e-10 0.0 payoff

(* ── European Put ─────────────────────────────── *)

let test_european_put () =
  let c = european_put ~strike:110.0 ~expiry:1.0 ~asset:"SPY" in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "ITM put payoff" ~tol:1e-10 10.0 payoff

(* ── Barrier Call ─────────────────────────────── *)

let test_barrier_call_knocked_out () =
  (* Up-and-out barrier at 95 with spot at 100 — should be knocked out *)
  let c = barrier_call ~strike:90.0 ~expiry:1.0 ~barrier:95.0
      ~barrier_type:`Up_and_out ~asset:"SPY" in
  (* Spot 100 > barrier 95, so Above(Spot, 95) is true,
     Not_obs(Above) is false, so cond takes the Zero branch *)
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "knocked out barrier call" ~tol:1e-10 0.0 payoff

(* ── Digital Option ───────────────────────────── *)

let test_digital_option_itm () =
  let c = digital_option ~strike:90.0 ~expiry:1.0 ~payout:100.0
      ~asset:"SPY" ~option_type:`Call in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "ITM digital call" ~tol:1e-10 100.0 payoff

let test_digital_option_otm () =
  let c = digital_option ~strike:110.0 ~expiry:1.0 ~payout:100.0
      ~asset:"SPY" ~option_type:`Call in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "OTM digital call" ~tol:1e-10 0.0 payoff

(* ── Observable evaluation ────────────────────── *)

let test_evaluate_observable () =
  let obs = BinOp (Sub, Spot "SPY", Const 90.0) in
  let v = evaluate_observable obs (simple_lookup 100.0) in
  check_float "observable eval" ~tol:1e-10 10.0 v

let test_evaluate_observable_binop_chain () =
  (* max(spot - strike, 0) *)
  let obs = BinOp (Max, BinOp (Sub, Spot "SPY", Const 110.0), Const 0.0) in
  let v = evaluate_observable obs (simple_lookup 100.0) in
  check_float "clamped observable" ~tol:1e-10 0.0 v

(* ── Obs bool evaluation ─────────────────────── *)

let test_evaluate_obs_bool_at () =
  Alcotest.(check bool) "at 1.0" true (evaluate_obs_bool (At 1.0) 1.0 (simple_lookup 100.0));
  Alcotest.(check bool) "not at 0.5" false (evaluate_obs_bool (At 1.0) 0.5 (simple_lookup 100.0))

let test_evaluate_obs_bool_above () =
  let cond = Above (Spot "SPY", 95.0) in
  Alcotest.(check bool) "100 > 95" true (evaluate_obs_bool cond 1.0 (simple_lookup 100.0));
  Alcotest.(check bool) "90 > 95" false (evaluate_obs_bool cond 1.0 (simple_lookup 90.0))

(* ── Cond ─────────────────────────────────────── *)

let test_cond_true_branch () =
  let c = cond (Above (Spot "SPY", 95.0))
      (Scale (Const 10.0, one USD))
      (Scale (Const 5.0, one USD)) in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "cond true branch" ~tol:1e-10 10.0 payoff

let test_cond_false_branch () =
  let c = cond (Above (Spot "SPY", 105.0))
      (Scale (Const 10.0, one USD))
      (Scale (Const 5.0, one USD)) in
  let payoff = payoff_at_maturity c 1.0 (simple_lookup 100.0) in
  check_float "cond false branch" ~tol:1e-10 5.0 payoff

(* ── Count spot refs ──────────────────────────── *)

let test_count_spot_refs () =
  let obs = BinOp (Add, BinOp (Add, Spot "SPY", Spot "SPY"), Spot "SPY") in
  Alcotest.(check int) "3 spot refs" 3 (count_spot_refs obs)

let test_count_spot_refs_const () =
  let obs = BinOp (Mul, Const 2.0, Const 3.0) in
  Alcotest.(check int) "0 spot refs" 0 (count_spot_refs obs)

(* ── Test runner ──────────────────────────────── *)

let () =
  Alcotest.run
    "combinator"
    [ ( "basic"
      , [ Alcotest.test_case "zero_payoff" `Quick test_zero_payoff
        ; Alcotest.test_case "one_payoff" `Quick test_one_payoff
        ; Alcotest.test_case "give_negates" `Quick test_give_negates
        ; Alcotest.test_case "and_sums" `Quick test_and_sums
        ; Alcotest.test_case "or_takes_max" `Quick test_or_takes_max
        ; Alcotest.test_case "scale_multiplies" `Quick test_scale_multiplies
        ] )
    ; ( "european"
      , [ Alcotest.test_case "call_itm" `Quick test_european_call_itm
        ; Alcotest.test_case "call_otm" `Quick test_european_call_otm
        ; Alcotest.test_case "put_itm" `Quick test_european_put
        ] )
    ; ( "exotic"
      , [ Alcotest.test_case "barrier_knocked_out" `Quick test_barrier_call_knocked_out
        ; Alcotest.test_case "digital_itm" `Quick test_digital_option_itm
        ; Alcotest.test_case "digital_otm" `Quick test_digital_option_otm
        ] )
    ; ( "observable"
      , [ Alcotest.test_case "evaluate" `Quick test_evaluate_observable
        ; Alcotest.test_case "binop_chain" `Quick test_evaluate_observable_binop_chain
        ; Alcotest.test_case "obs_bool_at" `Quick test_evaluate_obs_bool_at
        ; Alcotest.test_case "obs_bool_above" `Quick test_evaluate_obs_bool_above
        ; Alcotest.test_case "count_spot_refs" `Quick test_count_spot_refs
        ; Alcotest.test_case "count_spot_refs_const" `Quick test_count_spot_refs_const
        ] )
    ; ( "conditional"
      , [ Alcotest.test_case "cond_true" `Quick test_cond_true_branch
        ; Alcotest.test_case "cond_false" `Quick test_cond_false_branch
        ] )
    ]
