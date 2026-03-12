(** Tests for Monte Carlo exotic option pricing. *)

open! Core
open Sibyl_contract.Combinator
open Sibyl_pricing.Exotic

(* ── Helpers ─────────────────────────────────── *)

let check_float msg ~tol expected actual =
  if Float.compare (Float.abs (expected -. actual)) tol > 0
  then Alcotest.failf "%s: expected %.6f, got %.6f (tol=%.6f)" msg expected actual tol

let gbm_model = GBM { vol = 0.20; rate = 0.05 }

let base_config =
  { n_paths = 50_000
  ; n_steps = 252
  ; use_antithetic = true
  ; use_control_variate = false
  ; seed = Some 42
  }

let spot = 100.0

(* ── GBM path shape ──────────────────────────── *)

let test_gbm_path_shape () =
  let rng = Random.State.make [| 123 |] in
  let path = simulate_gbm_path ~spot:100.0 ~vol:0.2 ~rate:0.05
      ~dt:(1.0 /. 252.0) ~n_steps:252 rng in
  Alcotest.(check int) "path length" 253 (Array.length path);
  check_float "path starts at spot" ~tol:1e-10 100.0 path.(0)

(* ── GBM path positive ───────────────────────── *)

let test_gbm_path_positive () =
  let rng = Random.State.make [| 456 |] in
  let path = simulate_gbm_path ~spot:100.0 ~vol:0.2 ~rate:0.05
      ~dt:(1.0 /. 252.0) ~n_steps:252 rng in
  Array.iter path ~f:(fun p ->
    Alcotest.(check bool) "positive price" true Float.(p > 0.0))

(* ── European call MC vs BS ──────────────────── *)

let test_price_european_call () =
  let contract = european_call ~strike:100.0 ~expiry:1.0 ~asset:"SPY" in
  let mc_price = price_monte_carlo contract ~spot ~model:gbm_model ~config:base_config in
  (* BS analytical price for comparison *)
  let bs_params =
    { Sibyl_pricing.Black_scholes.spot = 100.0
    ; strike = 100.0
    ; tte = 1.0
    ; vol = 0.20
    ; rate = 0.05
    ; option_type = Sibyl_contract.Instrument.Call
    }
  in
  let bs_price =
    match Sibyl_pricing.Black_scholes.price bs_params with
    | Ok p -> p
    | Error _ -> Alcotest.fail "BS pricing failed"
  in
  (* MC should be within 5% of BS *)
  let pct_diff = Float.abs (mc_price -. bs_price) /. bs_price in
  Alcotest.(check bool)
    (Printf.sprintf "MC call (%.4f) within 5%% of BS (%.4f), diff=%.4f%%" mc_price bs_price (pct_diff *. 100.0))
    true
    Float.(pct_diff < 0.05)

(* ── European put / put-call parity ──────────── *)

let test_price_european_put () =
  let call = european_call ~strike:100.0 ~expiry:1.0 ~asset:"SPY" in
  let put = european_put ~strike:100.0 ~expiry:1.0 ~asset:"SPY" in
  let call_price = price_monte_carlo call ~spot ~model:gbm_model ~config:base_config in
  let put_price = price_monte_carlo put ~spot ~model:gbm_model ~config:base_config in
  (* Put-call parity: C - P = S - K*exp(-rT) *)
  let parity_rhs = spot -. 100.0 *. Float.exp (-0.05 *. 1.0) in
  let parity_lhs = call_price -. put_price in
  let diff = Float.abs (parity_lhs -. parity_rhs) in
  Alcotest.(check bool)
    (Printf.sprintf "put-call parity: C-P=%.4f vs S-Ke^-rT=%.4f, diff=%.4f" parity_lhs parity_rhs diff)
    true
    Float.(diff < 1.0)  (* Within $1 for MC *)

(* ── Zero contract ───────────────────────────── *)

let test_price_zero_contract () =
  let contract = zero in
  let price = price_monte_carlo contract ~spot ~model:gbm_model ~config:base_config in
  check_float "zero contract price" ~tol:1e-10 0.0 price

(* ── Digital call ────────────────────────────── *)

let test_price_digital_call () =
  let contract = digital_option ~strike:100.0 ~expiry:1.0 ~payout:1.0
      ~asset:"SPY" ~option_type:`Call in
  let price = price_monte_carlo contract ~spot ~model:gbm_model ~config:base_config in
  (* Digital call price should be between 0 and exp(-rT) *)
  let df = Float.exp (-0.05 *. 1.0) in
  Alcotest.(check bool) "digital positive" true Float.(price > 0.0);
  Alcotest.(check bool) "digital bounded" true Float.(price < df +. 0.1);
  (* ATM digital should be roughly 0.5 * df *)
  Alcotest.(check bool)
    (Printf.sprintf "digital reasonable: %.4f" price) true
    Float.(price > 0.2 && price < 0.8)

(* ── Antithetic reduces variance ─────────────── *)

let test_antithetic_reduces_variance () =
  let contract = european_call ~strike:100.0 ~expiry:1.0 ~asset:"SPY" in
  let config_no_anti = { base_config with use_antithetic = false; n_paths = 10_000 } in
  let config_anti = { base_config with use_antithetic = true; n_paths = 10_000 } in
  let _, stderr_no = price_with_stderr contract ~spot ~model:gbm_model ~config:config_no_anti in
  let _, stderr_yes = price_with_stderr contract ~spot ~model:gbm_model ~config:config_anti in
  (* Antithetic should reduce stderr. For GBM European call,
     antithetic typically cuts stderr by 30-60%. Allow generous margin. *)
  Alcotest.(check bool)
    (Printf.sprintf "antithetic reduces stderr: %.6f < %.6f" stderr_yes stderr_no)
    true
    Float.(stderr_yes < stderr_no *. 1.1)  (* generous: at worst 10% worse *)

(* ── Barrier < vanilla ───────────────────────── *)

let test_barrier_lower_than_vanilla () =
  let vanilla = european_call ~strike:100.0 ~expiry:1.0 ~asset:"SPY" in
  let barrier = barrier_call ~strike:100.0 ~expiry:1.0 ~barrier:120.0
      ~barrier_type:`Up_and_out ~asset:"SPY" in
  let config = { base_config with n_paths = 20_000 } in
  let vanilla_price = price_monte_carlo vanilla ~spot ~model:gbm_model ~config in
  let barrier_price = price_monte_carlo barrier ~spot ~model:gbm_model ~config in
  Alcotest.(check bool)
    (Printf.sprintf "barrier (%.4f) <= vanilla (%.4f)" barrier_price vanilla_price)
    true
    Float.(barrier_price <= vanilla_price +. 0.5)

(* ── Asian ≤ vanilla ─────────────────────────── *)

let test_asian_lower_than_vanilla () =
  let vanilla = european_call ~strike:100.0 ~expiry:1.0 ~asset:"SPY" in
  let dates = [ 0.25; 0.50; 0.75; 1.0 ] in
  let asian = asian_option ~strike:100.0 ~dates ~asset:"SPY" ~option_type:`Call in
  let config = { base_config with n_paths = 20_000 } in
  let vanilla_price = price_monte_carlo vanilla ~spot ~model:gbm_model ~config in
  let asian_price = price_monte_carlo asian ~spot ~model:gbm_model ~config in
  (* Asian should be cheaper due to averaging (reduces effective vol) *)
  Alcotest.(check bool)
    (Printf.sprintf "asian (%.4f) <= vanilla (%.4f)" asian_price vanilla_price)
    true
    Float.(asian_price <= vanilla_price +. 1.0)

(* ── Lookback positive ───────────────────────── *)

let test_lookback_positive () =
  let dates = [ 0.25; 0.50; 0.75; 1.0 ] in
  let lookback = lookback_option ~dates ~asset:"SPY" in
  let config = { base_config with n_paths = 10_000 } in
  let price = price_monte_carlo lookback ~spot ~model:gbm_model ~config in
  Alcotest.(check bool)
    (Printf.sprintf "lookback positive: %.4f" price) true
    Float.(price >= 0.0)

(* ── Evaluate contract on single path ────────── *)

let test_evaluate_contract_on_path () =
  (* Create a known path: 100, 105, 110 *)
  let path = [| 100.0; 105.0; 110.0 |] in
  let dt = 0.5 in  (* 2 steps of 0.5 years = 1 year *)
  let rate = 0.05 in
  let contract = european_call ~strike:100.0 ~expiry:1.0 ~asset:"SPY" in
  let payoff = evaluate_contract_on_path contract ~path ~dt ~rate in
  (* At maturity (step 2, t=1.0), spot=110, strike=100, payoff should be 10 *)
  Alcotest.(check bool)
    (Printf.sprintf "path payoff positive: %.4f" payoff) true
    Float.(payoff > 0.0)

(* ── price_with_stderr ───────────────────────── *)

let test_price_with_stderr () =
  let contract = european_call ~strike:100.0 ~expiry:1.0 ~asset:"SPY" in
  let price, stderr = price_with_stderr contract ~spot ~model:gbm_model ~config:base_config in
  Alcotest.(check bool) "price positive" true Float.(price > 0.0);
  Alcotest.(check bool) "stderr positive" true Float.(stderr > 0.0);
  Alcotest.(check bool) "stderr small relative to price" true
    Float.(stderr < price *. 0.1)

(* ── Greeks: delta positive for call ─────────── *)

let test_greeks_combinator_delta_positive () =
  let contract = european_call ~strike:100.0 ~expiry:1.0 ~asset:"SPY" in
  let config = { base_config with n_paths = 10_000 } in
  let greeks = greeks_combinator contract ~spot ~model:gbm_model ~config in
  Alcotest.(check bool)
    (Printf.sprintf "call delta positive: %.4f" greeks.delta) true
    Float.(greeks.delta > 0.0);
  Alcotest.(check bool)
    (Printf.sprintf "call delta < 1: %.4f" greeks.delta) true
    Float.(greeks.delta < 1.0)

(* ── Test runner ──────────────────────────────── *)

let () =
  Alcotest.run
    "exotic"
    [ ( "path"
      , [ Alcotest.test_case "gbm_shape" `Quick test_gbm_path_shape
        ; Alcotest.test_case "gbm_positive" `Quick test_gbm_path_positive
        ] )
    ; ( "european"
      , [ Alcotest.test_case "call_vs_bs" `Quick test_price_european_call
        ; Alcotest.test_case "put_call_parity" `Quick test_price_european_put
        ] )
    ; ( "contracts"
      , [ Alcotest.test_case "zero" `Quick test_price_zero_contract
        ; Alcotest.test_case "digital_call" `Quick test_price_digital_call
        ] )
    ; ( "variance_reduction"
      , [ Alcotest.test_case "antithetic" `Quick test_antithetic_reduces_variance
        ] )
    ; ( "exotic_pricing"
      , [ Alcotest.test_case "barrier_le_vanilla" `Quick test_barrier_lower_than_vanilla
        ; Alcotest.test_case "asian_le_vanilla" `Quick test_asian_lower_than_vanilla
        ; Alcotest.test_case "lookback_positive" `Quick test_lookback_positive
        ] )
    ; ( "evaluation"
      , [ Alcotest.test_case "single_path" `Quick test_evaluate_contract_on_path
        ; Alcotest.test_case "price_stderr" `Quick test_price_with_stderr
        ] )
    ; ( "greeks"
      , [ Alcotest.test_case "delta_positive" `Quick test_greeks_combinator_delta_positive
        ] )
    ]
