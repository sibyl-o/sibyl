(** Tests for Black-Scholes pricing — verify against known analytical values. *)

open Sibyl_contract.Instrument
open Sibyl_pricing

(* ── Helpers ─────────────────────────────────── *)

let check_float msg ~tol expected actual =
  if Float.compare (Float.abs (expected -. actual)) tol > 0
  then
    Alcotest.failf
      "%s: expected %.6f, got %.6f (tol=%.6f)"
      msg
      expected
      actual
      tol

let flt_gt a b = Float.compare a b > 0
let flt_lt a b = Float.compare a b < 0

(* ── Normal CDF tests ────────────────────────── *)

let test_norm_cdf_zero () =
  check_float "Φ(0) = 0.5" ~tol:1e-7 0.5 (Math_utils.norm_cdf 0.0)

let test_norm_cdf_positive () =
  check_float "Φ(1)" ~tol:1e-6 0.8413447 (Math_utils.norm_cdf 1.0)

let test_norm_cdf_negative () =
  check_float "Φ(-1)" ~tol:1e-6 0.1586553 (Math_utils.norm_cdf (-1.0))

let test_norm_cdf_large () =
  check_float "Φ(10)" ~tol:1e-10 1.0 (Math_utils.norm_cdf 10.0);
  check_float "Φ(-10)" ~tol:1e-10 0.0 (Math_utils.norm_cdf (-10.0))

let test_norm_cdf_symmetry () =
  let x = 1.96 in
  let sum = Math_utils.norm_cdf x +. Math_utils.norm_cdf (-.x) in
  check_float "Φ(x)+Φ(-x)=1" ~tol:1e-7 1.0 sum

let test_norm_pdf_zero () =
  check_float "φ(0)" ~tol:1e-7 0.3989422804 (Math_utils.norm_pdf 0.0)

(* ── Black-Scholes call pricing ──────────────── *)

let test_bs_call_atm () =
  let params =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Call }
  in
  match Black_scholes.price params with
  | Ok p -> check_float "ATM call" ~tol:0.01 10.4506 p
  | Error e ->
    Alcotest.failf "BS error: %s" (Core.Sexp.to_string (Black_scholes.sexp_of_error e))

let test_bs_put_atm () =
  let params =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Put }
  in
  match Black_scholes.price params with
  | Ok p -> check_float "ATM put" ~tol:0.01 5.5735 p
  | Error e ->
    Alcotest.failf "BS error: %s" (Core.Sexp.to_string (Black_scholes.sexp_of_error e))

let test_bs_put_call_parity () =
  let call_params =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Call }
  in
  let put_params = { call_params with option_type = Put } in
  match Black_scholes.price call_params, Black_scholes.price put_params with
  | Ok c, Ok p ->
    let lhs = c -. p in
    let rhs = 100.0 -. (100.0 *. Float.exp (-0.05 *. 1.0)) in
    check_float "put-call parity" ~tol:1e-6 rhs lhs
  | _ -> Alcotest.fail "BS price failed"

let test_bs_deep_itm_call () =
  let params =
    Black_scholes.
      { spot = 200.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Call }
  in
  match Black_scholes.price params with
  | Ok p ->
    let intrinsic = 200.0 -. (100.0 *. Float.exp (-0.05)) in
    check_float "deep ITM call ~ intrinsic" ~tol:1.0 intrinsic p
  | Error _ -> Alcotest.fail "BS price failed"

let test_bs_deep_otm_call () =
  let params =
    Black_scholes.
      { spot = 50.0; strike = 200.0; tte = 0.1; vol = 0.20; rate = 0.05; option_type = Call }
  in
  match Black_scholes.price params with
  | Ok p -> check_float "deep OTM call ~ 0" ~tol:0.01 0.0 p
  | Error _ -> Alcotest.fail "BS price failed"

(* ── Greeks tests ────────────────────────────── *)

let test_bs_call_delta_atm () =
  let params =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Call }
  in
  match Black_scholes.greeks params with
  | Ok g ->
    Alcotest.(check bool) "call delta > 0.5" true (flt_gt g.delta 0.5);
    Alcotest.(check bool) "call delta < 0.7" true (flt_lt g.delta 0.7)
  | Error _ -> Alcotest.fail "BS greeks failed"

let test_bs_put_delta_atm () =
  let params =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Put }
  in
  match Black_scholes.greeks params with
  | Ok g ->
    Alcotest.(check bool) "put delta < -0.3" true (flt_lt g.delta (-0.3));
    Alcotest.(check bool) "put delta > -0.7" true (flt_gt g.delta (-0.7))
  | Error _ -> Alcotest.fail "BS greeks failed"

let test_bs_gamma_positive () =
  let params =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Call }
  in
  match Black_scholes.greeks params with
  | Ok g -> Alcotest.(check bool) "gamma > 0" true (flt_gt g.gamma 0.0)
  | Error _ -> Alcotest.fail "BS greeks failed"

let test_bs_call_put_gamma_equal () =
  let base =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Call }
  in
  match Black_scholes.greeks base, Black_scholes.greeks { base with option_type = Put } with
  | Ok cg, Ok pg ->
    check_float "call gamma = put gamma" ~tol:1e-10 cg.gamma pg.gamma
  | _ -> Alcotest.fail "BS greeks failed"

let test_bs_theta_negative () =
  let params =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Call }
  in
  match Black_scholes.greeks params with
  | Ok g -> Alcotest.(check bool) "theta < 0" true (flt_lt g.theta 0.0)
  | Error _ -> Alcotest.fail "BS greeks failed"

let test_bs_vega_positive () =
  let params =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Call }
  in
  match Black_scholes.greeks params with
  | Ok g -> Alcotest.(check bool) "vega > 0" true (flt_gt g.vega 0.0)
  | Error _ -> Alcotest.fail "BS greeks failed"

let test_bs_call_put_vega_equal () =
  let base =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Call }
  in
  match Black_scholes.greeks base, Black_scholes.greeks { base with option_type = Put } with
  | Ok cg, Ok pg ->
    check_float "call vega = put vega" ~tol:1e-10 cg.vega pg.vega
  | _ -> Alcotest.fail "BS greeks failed"

(* ── Error handling ──────────────────────────── *)

let test_bs_invalid_inputs () =
  let base =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.20; rate = 0.05; option_type = Call }
  in
  let check_err msg params =
    match Black_scholes.price params with
    | Error _ -> ()
    | Ok _ -> Alcotest.fail (msg ^ ": expected error")
  in
  check_err "zero spot" { base with spot = 0.0 };
  check_err "negative strike" { base with strike = -1.0 };
  check_err "zero tte" { base with tte = 0.0 };
  check_err "negative vol" { base with vol = -0.1 }

(* ── Implied vol ─────────────────────────────── *)

let test_implied_vol_roundtrip () =
  let params =
    Black_scholes.
      { spot = 100.0; strike = 100.0; tte = 1.0; vol = 0.25; rate = 0.05; option_type = Call }
  in
  match Black_scholes.price params with
  | Error _ -> Alcotest.fail "price failed"
  | Ok market_price ->
    let iv =
      Black_scholes.implied_vol
        ~spot:100.0
        ~strike:100.0
        ~tte:1.0
        ~rate:0.05
        ~option_type:Call
        ~market_price
        ()
    in
    (match iv with
     | Some v -> check_float "IV round-trip" ~tol:1e-6 0.25 v
     | None -> Alcotest.fail "IV did not converge")

(* ── Crypto-scale test ───────────────────────── *)

let test_bs_btc_option () =
  let params =
    Black_scholes.
      { spot = 95000.0
      ; strike = 100000.0
      ; tte = 30.0 /. 365.0
      ; vol = 0.65
      ; rate = 0.05
      ; option_type = Call
      }
  in
  match Black_scholes.price_and_greeks params with
  | Ok r ->
    Alcotest.(check bool) "BTC call price > 0" true (flt_gt r.price 0.0);
    Alcotest.(check bool) "BTC call price < spot" true (flt_lt r.price 95000.0);
    Alcotest.(check bool) "BTC call delta < 0.5" true (flt_lt r.greeks.delta 0.5);
    Alcotest.(check bool) "BTC call delta > 0" true (flt_gt r.greeks.delta 0.0)
  | Error _ -> Alcotest.fail "BTC option price failed"

(* ── Test runner ─────────────────────────────── *)

let () =
  Alcotest.run
    "pricing"
    [ ( "norm_cdf"
      , [ Alcotest.test_case "zero" `Quick test_norm_cdf_zero
        ; Alcotest.test_case "positive" `Quick test_norm_cdf_positive
        ; Alcotest.test_case "negative" `Quick test_norm_cdf_negative
        ; Alcotest.test_case "large" `Quick test_norm_cdf_large
        ; Alcotest.test_case "symmetry" `Quick test_norm_cdf_symmetry
        ; Alcotest.test_case "pdf_zero" `Quick test_norm_pdf_zero
        ] )
    ; ( "black_scholes"
      , [ Alcotest.test_case "call_atm" `Quick test_bs_call_atm
        ; Alcotest.test_case "put_atm" `Quick test_bs_put_atm
        ; Alcotest.test_case "put_call_parity" `Quick test_bs_put_call_parity
        ; Alcotest.test_case "deep_itm_call" `Quick test_bs_deep_itm_call
        ; Alcotest.test_case "deep_otm_call" `Quick test_bs_deep_otm_call
        ; Alcotest.test_case "invalid_inputs" `Quick test_bs_invalid_inputs
        ; Alcotest.test_case "btc_option" `Quick test_bs_btc_option
        ] )
    ; ( "greeks"
      , [ Alcotest.test_case "call_delta_atm" `Quick test_bs_call_delta_atm
        ; Alcotest.test_case "put_delta_atm" `Quick test_bs_put_delta_atm
        ; Alcotest.test_case "gamma_positive" `Quick test_bs_gamma_positive
        ; Alcotest.test_case "call_put_gamma" `Quick test_bs_call_put_gamma_equal
        ; Alcotest.test_case "theta_negative" `Quick test_bs_theta_negative
        ; Alcotest.test_case "vega_positive" `Quick test_bs_vega_positive
        ; Alcotest.test_case "call_put_vega" `Quick test_bs_call_put_vega_equal
        ] )
    ; ( "implied_vol"
      , [ Alcotest.test_case "roundtrip" `Quick test_implied_vol_roundtrip
        ] )
    ]
