(** Tests for SABR stochastic volatility model (Hagan et al. 2002, β=1). *)

open! Core
open Sibyl_pricing

(* ── Helpers ─────────────────────────────────── *)

let default_params : Sabr.params = { alpha = 0.20; rho = -0.3; nu = 0.40 }

let make_vol_point ~strike ~tte_years ~iv =
  let log_m = Float.log (strike /. 100.0) in
  Vol_surface.{ strike; tte_years; iv; log_moneyness = log_m }

(* ── 1. ATM implied vol ≈ alpha (corrected) ──── *)

let test_atm_implied_vol () =
  (* K = F → ATM case, σ ≈ α * (1 + correction * T) *)
  let p = default_params in
  match Sabr.implied_vol p ~f:100.0 ~k:100.0 ~tte:0.25 with
  | None -> Alcotest.fail "expected Some for ATM"
  | Some iv ->
    (* Should be close to alpha = 0.20 *)
    Alcotest.(check bool) "ATM IV near alpha"
      true Float.(Float.abs (iv -. p.alpha) < 0.02)

(* ── 2. Known values: verify Hagan formula ────── *)

let test_hagan_known_values () =
  (* α=0.20, ρ=-0.3, ν=0.40, F=100, T=1.0 *)
  let p = default_params in
  (* OTM put: K=80 should have higher IV than ATM *)
  let atm_iv = Sabr.implied_vol p ~f:100.0 ~k:100.0 ~tte:1.0 in
  let put_iv = Sabr.implied_vol p ~f:100.0 ~k:80.0 ~tte:1.0 in
  match atm_iv, put_iv with
  | Some a, Some b ->
    Alcotest.(check bool) "put IV > ATM IV (skew)"
      true Float.(b > a)
  | _ -> Alcotest.fail "expected Some for both"

(* ── 3. Negative rho → put IV > call IV (skew) ─ *)

let test_skew_direction () =
  let p = { Sabr.alpha = 0.25; rho = -0.5; nu = 0.35 } in
  let put_iv = Sabr.implied_vol p ~f:100.0 ~k:85.0 ~tte:0.5 in
  let call_iv = Sabr.implied_vol p ~f:100.0 ~k:115.0 ~tte:0.5 in
  match put_iv, call_iv with
  | Some piv, Some civ ->
    Alcotest.(check bool) "negative skew: put > call" true Float.(piv > civ)
  | _ -> Alcotest.fail "expected Some"

(* ── 4. ν=0 reduces to flat vol ≈ α ──────────── *)

let test_nu_zero_flat () =
  let p = { Sabr.alpha = 0.30; rho = 0.0; nu = 0.0 } in
  let iv_80 = Sabr.implied_vol p ~f:100.0 ~k:80.0 ~tte:1.0 in
  let iv_100 = Sabr.implied_vol p ~f:100.0 ~k:100.0 ~tte:1.0 in
  let iv_120 = Sabr.implied_vol p ~f:100.0 ~k:120.0 ~tte:1.0 in
  match iv_80, iv_100, iv_120 with
  | Some a, Some b, Some c ->
    (* All should be ≈ alpha = 0.30. nu=0 means z=0, so z/x(z) → 1 in the limit *)
    (* ATM is exact; OTM will be close since ν=0 kills the smile *)
    Alcotest.(check (float 0.01)) "ATM = alpha" 0.30 b;
    Alcotest.(check bool) "80 near alpha" true Float.(Float.abs (a -. 0.30) < 0.05);
    Alcotest.(check bool) "120 near alpha" true Float.(Float.abs (c -. 0.30) < 0.05)
  | _ -> Alcotest.fail "expected Some for all"

(* ── 5. Deep OTM put → higher IV (left wing) ─── *)

let test_extreme_strike_low () =
  let p = default_params in
  let atm = Sabr.implied_vol p ~f:100.0 ~k:100.0 ~tte:1.0 in
  let deep_otm = Sabr.implied_vol p ~f:100.0 ~k:50.0 ~tte:1.0 in
  match atm, deep_otm with
  | Some a, Some d ->
    Alcotest.(check bool) "deep OTM put > ATM" true Float.(d > a)
  | _ -> Alcotest.fail "expected Some"

(* ── 6. Deep OTM call → higher IV (right wing) ── *)

let test_extreme_strike_high () =
  let p = { Sabr.alpha = 0.20; rho = 0.0; nu = 0.50 } in
  (* ρ=0 → symmetric smile, so right wing should also be above ATM *)
  let atm = Sabr.implied_vol p ~f:100.0 ~k:100.0 ~tte:1.0 in
  let deep_otm = Sabr.implied_vol p ~f:100.0 ~k:200.0 ~tte:1.0 in
  match atm, deep_otm with
  | Some a, Some d ->
    Alcotest.(check bool) "deep OTM call > ATM (symmetric smile)" true Float.(d > a)
  | _ -> Alcotest.fail "expected Some"

(* ── 7. Calibrate synthetic smile ─────────────── *)

let test_calibrate_synthetic () =
  (* Generate vol points from known SABR params, then recover them *)
  let true_params = { Sabr.alpha = 0.25; rho = -0.25; nu = 0.35 } in
  let f = 100.0 in
  let strikes = [| 75.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 120.0; 130.0 |] in
  let tte = 0.5 in
  let points = Array.to_list (Array.filter_map strikes ~f:(fun k ->
    match Sabr.implied_vol true_params ~f ~k ~tte with
    | Some iv ->
      let log_m = Float.log (k /. f) in
      Some Vol_surface.{ strike = k; tte_years = tte; iv; log_moneyness = log_m }
    | None -> None))
  in
  match Sabr.calibrate points ~spot:100.0 ~rate:0.0 with
  | None -> Alcotest.fail "calibration should succeed on synthetic data"
  | Some fitted ->
    (* Recovered params should be close to true *)
    Alcotest.(check (float 0.03)) "alpha" true_params.alpha fitted.alpha;
    Alcotest.(check (float 0.15)) "rho" true_params.rho fitted.rho;
    Alcotest.(check (float 0.15)) "nu" true_params.nu fitted.nu

(* ── 8. Calibrate too few points → None ────────── *)

let test_calibrate_too_few () =
  let points = [
    make_vol_point ~strike:90.0 ~tte_years:0.5 ~iv:0.25;
    make_vol_point ~strike:100.0 ~tte_years:0.5 ~iv:0.20;
    make_vol_point ~strike:110.0 ~tte_years:0.5 ~iv:0.22;
  ] in
  match Sabr.calibrate points ~spot:100.0 ~rate:0.0 with
  | None -> ()
  | Some _ -> Alcotest.fail "should return None for < 4 points"

(* ── 9. Calibrate bad data → None (high residual) *)

let test_calibrate_bad_data () =
  (* Random garbage IVs that don't form any coherent smile *)
  let points = [
    make_vol_point ~strike:80.0 ~tte_years:0.5 ~iv:0.01;
    make_vol_point ~strike:90.0 ~tte_years:0.5 ~iv:5.00;
    make_vol_point ~strike:100.0 ~tte_years:0.5 ~iv:0.02;
    make_vol_point ~strike:110.0 ~tte_years:0.5 ~iv:3.00;
    make_vol_point ~strike:120.0 ~tte_years:0.5 ~iv:0.01;
  ] in
  match Sabr.calibrate points ~spot:100.0 ~rate:0.0 with
  | None -> ()
  | Some _ -> Alcotest.fail "should return None for bad data"

(* ── 10. Price call ATM ─────────────────────────── *)

let test_price_call_atm () =
  let p = { Sabr.alpha = 0.25; rho = -0.2; nu = 0.30 } in
  match Sabr.price p ~spot:100.0 ~strike:100.0 ~tte:0.25 ~rate:0.05
          ~option_type:Sibyl_contract.Instrument.Call with
  | None -> Alcotest.fail "ATM call should price"
  | Some px ->
    (* ATM call ≈ 0.4 * σ * √T * S ≈ 0.4 * 0.25 * 0.5 * 100 = 5.0 *)
    Alcotest.(check bool) "reasonable ATM call price"
      true Float.(px > 1.0 && px < 20.0)

(* ── 11. Put-call parity ──────────────────────── *)

let test_put_call_parity () =
  let p = { Sabr.alpha = 0.20; rho = -0.25; nu = 0.35 } in
  let spot = 100.0 and strike = 105.0 and tte = 0.5 and rate = 0.05 in
  let call = Sabr.price p ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Call in
  let put = Sabr.price p ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Put in
  match call, put with
  | Some c, Some pv ->
    (* Put-call parity: C - P = S - K*exp(-rT) *)
    let parity_rhs = spot -. strike *. Float.exp (Float.neg rate *. tte) in
    let diff = Float.abs ((c -. pv) -. parity_rhs) in
    Alcotest.(check bool) "put-call parity holds"
      true Float.(diff < 0.10)
  | _ -> Alcotest.fail "both call and put should price"

(* ── 12. Invalid inputs → None ──────────────────── *)

let test_invalid_inputs () =
  let p = default_params in
  (* Negative TTE *)
  let r1 = Sabr.implied_vol p ~f:100.0 ~k:100.0 ~tte:(-0.1) in
  Alcotest.(check bool) "neg tte → None" true (Option.is_none r1);
  (* Zero strike *)
  let r2 = Sabr.implied_vol p ~f:100.0 ~k:0.0 ~tte:1.0 in
  Alcotest.(check bool) "zero strike → None" true (Option.is_none r2);
  (* Zero alpha *)
  let p2 = { Sabr.alpha = 0.0; rho = -0.3; nu = 0.4 } in
  let r3 = Sabr.implied_vol p2 ~f:100.0 ~k:100.0 ~tte:1.0 in
  Alcotest.(check bool) "zero alpha → None" true (Option.is_none r3)

(* ── 13. Vol arb with SABR surface_model ────────── *)

let test_vol_arb_sabr_mode () =
  let btc_perp = Sibyl_contract.Instrument.Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit } in
  let config : Sibyl_trading.Vol_arb.config =
    { entry_z = 2.0; exit_z = 0.5; max_lots = 5; refit_ticks = 10
    ; instrument = btc_perp; rate = 0.05; surface_model = SABR } in
  let state = Sibyl_trading.Vol_arb.create config ~spot_price:95000.0 in
  Alcotest.(check bool) "no SABR surface" true (Option.is_none state.sabr_surface);
  Alcotest.(check bool) "no SVI surface" true (Option.is_none state.surface)

(* ── 14. Positive rho → call IV > put IV ────────── *)

let test_positive_rho_skew () =
  let p = { Sabr.alpha = 0.25; rho = 0.5; nu = 0.40 } in
  let put_iv = Sabr.implied_vol p ~f:100.0 ~k:85.0 ~tte:0.5 in
  let call_iv = Sabr.implied_vol p ~f:100.0 ~k:115.0 ~tte:0.5 in
  match put_iv, call_iv with
  | Some piv, Some civ ->
    Alcotest.(check bool) "positive rho: call > put" true Float.(civ > piv)
  | _ -> Alcotest.fail "expected Some"

(* ── 15. Implied vol is positive ─────────────────── *)

let test_implied_vol_positive () =
  let p = default_params in
  let strikes = [ 50.0; 75.0; 90.0; 100.0; 110.0; 130.0; 200.0 ] in
  List.iter strikes ~f:(fun k ->
    match Sabr.implied_vol p ~f:100.0 ~k ~tte:1.0 with
    | None -> Alcotest.fail (sprintf "None for K=%.0f" k)
    | Some iv ->
      Alcotest.(check bool) (sprintf "IV positive for K=%.0f" k)
        true Float.(iv > 0.0))

(* ── Wing check: normal params → true ── *)
let test_wing_check_normal () =
  let p = { Sabr.alpha = 0.20; rho = -0.3; nu = 0.40 } in
  let ok = Sabr.wing_check p ~f:100.0 ~tte:1.0 in
  Alcotest.(check bool) "wings healthy" true ok

(* ── Wing check: extreme params (doesn't crash) ── *)
let test_wing_check_extreme () =
  let p = { Sabr.alpha = 5.0; rho = -0.99; nu = 5.0 } in
  let _ok = Sabr.wing_check p ~f:100.0 ~tte:1.0 in
  ()

(* ── Wing check: invalid inputs → false ── *)
let test_wing_check_invalid () =
  let p = default_params in
  Alcotest.(check bool) "f=0" false (Sabr.wing_check p ~f:0.0 ~tte:1.0);
  Alcotest.(check bool) "tte=0" false (Sabr.wing_check p ~f:100.0 ~tte:0.0)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "sabr"
    [ ( "implied_vol"
      , [ Alcotest.test_case "atm" `Quick test_atm_implied_vol
        ; Alcotest.test_case "known_values" `Quick test_hagan_known_values
        ; Alcotest.test_case "negative_skew" `Quick test_skew_direction
        ; Alcotest.test_case "nu_zero_flat" `Quick test_nu_zero_flat
        ; Alcotest.test_case "extreme_low" `Quick test_extreme_strike_low
        ; Alcotest.test_case "extreme_high" `Quick test_extreme_strike_high
        ; Alcotest.test_case "positive_rho" `Quick test_positive_rho_skew
        ; Alcotest.test_case "all_positive" `Quick test_implied_vol_positive
        ; Alcotest.test_case "invalid_inputs" `Quick test_invalid_inputs
        ] )
    ; ( "calibrate"
      , [ Alcotest.test_case "synthetic" `Quick test_calibrate_synthetic
        ; Alcotest.test_case "too_few" `Quick test_calibrate_too_few
        ; Alcotest.test_case "bad_data" `Quick test_calibrate_bad_data
        ] )
    ; ( "price"
      , [ Alcotest.test_case "call_atm" `Quick test_price_call_atm
        ; Alcotest.test_case "put_call_parity" `Quick test_put_call_parity
        ] )
    ; ( "wing_check"
      , [ Alcotest.test_case "normal" `Quick test_wing_check_normal
        ; Alcotest.test_case "extreme" `Quick test_wing_check_extreme
        ; Alcotest.test_case "invalid" `Quick test_wing_check_invalid
        ] )
    ; ( "integration"
      , [ Alcotest.test_case "vol_arb_sabr_mode" `Quick test_vol_arb_sabr_mode
        ] )
    ]
