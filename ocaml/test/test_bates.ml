(** Tests for Bates (1996) stochastic-vol-with-jumps model.

    Phase 2 scope: characteristic-function properties, pricing, and
    BS-equivalent IV inversion.  Calibration + Monte Carlo tail
    simulation arrive in Phase 3. *)

open! Core
open Sibyl_pricing

module C = Stdlib.Complex

(* ── Helpers ─────────────────────────────────── *)

let default_heston : Heston.params =
  { v0 = 0.04; kappa = 2.0; theta = 0.04; sigma = 0.30; rho = -0.7 }

let default_jump : Bates.jump_params =
  { intensity = 1.0; mean = -0.10; vol_jump = 0.20 }

let default_params : Bates.params =
  { heston = default_heston; jump = default_jump }

let no_jump : Bates.jump_params = { intensity = 0.0; mean = 0.0; vol_jump = 0.0 }

let fwd ~spot ~rate ~tte = spot *. Float.exp (rate *. tte)

(* ── 1. phi(0) = 1 ─────────────────────────── *)

let test_char_fn_at_zero () =
  let phi = Bates.char_fn default_params ~r:0.05 ~tau:1.0 C.zero in
  Alcotest.(check (float 1e-10)) "Re[phi(0)] = 1" 1.0 phi.re;
  Alcotest.(check (float 1e-10)) "Im[phi(0)] = 0" 0.0 phi.im

(* ── 2. Conjugate symmetry: phi(-u) = conj(phi(u)) ── *)

let test_char_fn_conjugate_symmetry () =
  let u = C.{ re = 1.5; im = 0.0 } in
  let phi_u = Bates.char_fn default_params ~r:0.05 ~tau:0.5 u in
  let phi_neg_u = Bates.char_fn default_params ~r:0.05 ~tau:0.5 (C.neg u) in
  let conj_phi_u = C.conj phi_u in
  Alcotest.(check (float 1e-8)) "Re symmetry" conj_phi_u.re phi_neg_u.re;
  Alcotest.(check (float 1e-8)) "Im symmetry" conj_phi_u.im phi_neg_u.im

(* ── 3. λ = 0 ⇒ Bates CF degenerates to Heston ── *)

let test_char_fn_no_jumps_equals_heston () =
  let p = { Bates.heston = default_heston; jump = no_jump } in
  let r = 0.05 and tau = 0.5 in
  let u = C.{ re = 0.7; im = 0.0 } in
  let phi_b = Bates.char_fn p ~r ~tau u in
  let phi_h = Heston.char_fn default_heston ~r ~tau u in
  Alcotest.(check (float 1e-10)) "Re matches Heston" phi_h.re phi_b.re;
  Alcotest.(check (float 1e-10)) "Im matches Heston" phi_h.im phi_b.im

(* ── 4. λ = 0 ⇒ pricing matches Heston ─────── *)

let test_price_no_jumps_matches_heston () =
  let p = { Bates.heston = default_heston; jump = no_jump } in
  let spot = 100.0 and strike = 100.0 and tte = 0.5 and rate = 0.05 in
  match
    Bates.price p ~spot ~strike ~tte ~rate
      ~option_type:Sibyl_contract.Instrument.Call,
    Heston.price default_heston ~spot ~strike ~tte ~rate
      ~option_type:Sibyl_contract.Instrument.Call
  with
  | Some pb, Some ph ->
    Alcotest.(check (float 1e-6)) "Bates(λ=0) ≈ Heston" ph pb
  | _ -> Alcotest.fail "both should price"

(* ── 5. ATM call sane ──────────────────────── *)

let test_price_call_atm () =
  match
    Bates.price default_params ~spot:100.0 ~strike:100.0 ~tte:0.25
      ~rate:0.05 ~option_type:Sibyl_contract.Instrument.Call
  with
  | None -> Alcotest.fail "ATM call should price"
  | Some px ->
    Alcotest.(check bool) "reasonable ATM call price"
      true Float.(px > 1.0 && px < 30.0)

(* ── 6. Put-call parity ────────────────────── *)

let test_put_call_parity () =
  let spot = 100.0 and strike = 105.0 and tte = 0.5 and rate = 0.05 in
  let call =
    Bates.price default_params ~spot ~strike ~tte ~rate
      ~option_type:Sibyl_contract.Instrument.Call
  in
  let put =
    Bates.price default_params ~spot ~strike ~tte ~rate
      ~option_type:Sibyl_contract.Instrument.Put
  in
  match call, put with
  | Some c, Some pv ->
    let parity_rhs = spot -. strike *. Float.exp (Float.neg rate *. tte) in
    let diff = Float.abs ((c -. pv) -. parity_rhs) in
    Alcotest.(check bool) "put-call parity holds" true Float.(diff < 1e-5)
  | _ -> Alcotest.fail "both should price"

(* ── 7. Jumps lift OTM put vs Heston ───────── *)

let test_jumps_raise_otm_put_vs_heston () =
  let spot = 100.0 and strike = 80.0 and tte = 0.5 and rate = 0.05 in
  let bates_price =
    Bates.price default_params ~spot ~strike ~tte ~rate
      ~option_type:Sibyl_contract.Instrument.Put
  in
  let heston_price =
    Heston.price default_heston ~spot ~strike ~tte ~rate
      ~option_type:Sibyl_contract.Instrument.Put
  in
  match bates_price, heston_price with
  | Some pb, Some ph ->
    Alcotest.(check bool) "Bates OTM put > Heston OTM put" true Float.(pb > ph);
    Alcotest.(check bool) "lift > 1 cent" true Float.(pb -. ph > 0.01)
  | _ -> Alcotest.fail "both should price"

(* ── 8. More negative μ_J ⇒ pricier OTM put ── *)

let test_negative_skew_increases_with_jump_mean () =
  let mild = { default_params with jump = { default_jump with mean = -0.05 } } in
  let severe = { default_params with jump = { default_jump with mean = -0.20 } } in
  let spot = 100.0 and strike = 80.0 and tte = 0.5 and rate = 0.05 in
  let put_mild =
    Bates.price mild ~spot ~strike ~tte ~rate
      ~option_type:Sibyl_contract.Instrument.Put
  in
  let put_severe =
    Bates.price severe ~spot ~strike ~tte ~rate
      ~option_type:Sibyl_contract.Instrument.Put
  in
  match put_mild, put_severe with
  | Some pm, Some ps ->
    Alcotest.(check bool) "severe-jump put > mild-jump put" true Float.(ps > pm)
  | _ -> Alcotest.fail "both should price"

(* ── 9. Higher intensity ⇒ pricier OTM put ─── *)

let test_higher_intensity_increases_otm_put () =
  let low =
    { default_params with jump = { default_jump with intensity = 0.5 } }
  in
  let high =
    { default_params with jump = { default_jump with intensity = 3.0 } }
  in
  let spot = 100.0 and strike = 85.0 and tte = 0.5 and rate = 0.05 in
  let put_low =
    Bates.price low ~spot ~strike ~tte ~rate
      ~option_type:Sibyl_contract.Instrument.Put
  in
  let put_high =
    Bates.price high ~spot ~strike ~tte ~rate
      ~option_type:Sibyl_contract.Instrument.Put
  in
  match put_low, put_high with
  | Some pl, Some ph ->
    Alcotest.(check bool) "high-λ put > low-λ put" true Float.(ph > pl)
  | _ -> Alcotest.fail "both should price"

(* ── 10. ATM IV inverts positive & plausible ── *)

let test_implied_vol_atm () =
  let spot = 100.0 and rate = 0.05 and tte = 0.5 in
  let f = fwd ~spot ~rate ~tte in
  match Bates.implied_vol default_params ~f ~k:spot ~tte ~rate with
  | None -> Alcotest.fail "ATM IV should invert"
  | Some iv ->
    Alcotest.(check bool) "Bates ATM IV positive" true Float.(iv > 0.0);
    Alcotest.(check bool) "Bates ATM IV plausible" true Float.(iv < 1.0)

(* ── 11. Bates ATM IV > Heston ATM IV ─────── *)

let test_implied_vol_lifts_above_heston () =
  let spot = 100.0 and rate = 0.05 and tte = 0.5 in
  let f = fwd ~spot ~rate ~tte in
  let bates_iv = Bates.implied_vol default_params ~f ~k:spot ~tte ~rate in
  let heston_iv = Heston.implied_vol default_heston ~f ~k:spot ~tte ~rate in
  match bates_iv, heston_iv with
  | Some bi, Some hi ->
    Alcotest.(check bool) "Bates IV > Heston IV (jump premium)" true Float.(bi > hi)
  | _ -> Alcotest.fail "both IVs should invert"

(* ── 12. Degenerate inputs return None ────── *)

let test_invalid_inputs_return_none () =
  let call k =
    Bates.price default_params ~spot:100.0 ~strike:k ~tte:0.25
      ~rate:0.05 ~option_type:Sibyl_contract.Instrument.Call
  in
  Alcotest.(check bool) "zero strike → None" true (Option.is_none (call 0.0));
  Alcotest.(check bool) "negative strike → None" true (Option.is_none (call (-1.0)));
  let zero_tte =
    Bates.price default_params ~spot:100.0 ~strike:100.0 ~tte:0.0
      ~rate:0.05 ~option_type:Sibyl_contract.Instrument.Call
  in
  Alcotest.(check bool) "zero tte → None" true (Option.is_none zero_tte);
  let bad_jump : Bates.jump_params =
    { intensity = -0.5; mean = -0.10; vol_jump = 0.20 }
  in
  let p_bad = { default_params with jump = bad_jump } in
  let neg_intensity =
    Bates.price p_bad ~spot:100.0 ~strike:100.0 ~tte:0.25
      ~rate:0.05 ~option_type:Sibyl_contract.Instrument.Call
  in
  Alcotest.(check bool) "negative intensity → None" true (Option.is_none neg_intensity)

(* ── 13. of_heston attaches documented defaults ── *)

let test_of_heston_defaults () =
  let p = Bates.of_heston default_heston in
  Alcotest.(check (float 1e-12)) "default λ" 1.0 p.jump.intensity;
  Alcotest.(check (float 1e-12)) "default μ_J" (-0.10) p.jump.mean;
  Alcotest.(check (float 1e-12)) "default σ_J" 0.20 p.jump.vol_jump;
  Alcotest.(check (float 1e-12)) "v0 preserved" default_heston.v0 p.heston.v0;
  Alcotest.(check (float 1e-12)) "rho preserved" default_heston.rho p.heston.rho

(* ── Phase 3 coverage ──────────────────────── *)

let make_vol_point ~strike ~tte_years ~iv : Vol_surface.vol_point =
  let log_m = Float.log (strike /. 100.0) in
  { strike; tte_years; iv; log_moneyness = log_m }

(* Generate a synthetic vol surface from a known Bates by pricing across
   a strike × tenor grid and inverting to BS IV via [Bates.implied_vol]. *)
let make_synthetic_points (p : Bates.params) ~spot ~rate
    ~(strikes : float array) ~(tenors : float array) : Vol_surface.vol_point list
  =
  let pts = ref [] in
  Array.iter tenors ~f:(fun tte ->
    Array.iter strikes ~f:(fun k ->
      let f = fwd ~spot ~rate ~tte in
      match Bates.implied_vol p ~f ~k ~tte ~rate with
      | Some iv ->
        let log_m = Float.log (k /. spot) in
        pts := { Vol_surface.strike = k; tte_years = tte; iv;
                 log_moneyness = log_m } :: !pts
      | None -> ()));
  !pts

(* ── 14. calibrate too-few-points → None ─── *)

let test_calibrate_too_few_points () =
  let pts =
    [ make_vol_point ~strike:90.0 ~tte_years:0.25 ~iv:0.25
    ; make_vol_point ~strike:100.0 ~tte_years:0.25 ~iv:0.20
    ; make_vol_point ~strike:110.0 ~tte_years:0.25 ~iv:0.22
    ]
  in
  match Bates.calibrate pts ~spot:100.0 ~rate:0.05 with
  | None -> ()
  | Some _ -> Alcotest.fail "should refuse < 8 points"

(* ── 15. Calibrate-roundtrip on synthetic Bates ── *)

let test_calibrate_synthetic_roundtrip () =
  (* Joint Bates calibration on a single underlying is well-known to be
     under-identified for jump params at a limited strike × tenor grid
     — the SV and jump components trade off freely.  This test checks
     the *useful* properties for the Festina stress_headroom use-case:
     (a) the calibrator finds a fit that prices the synthetic surface
     well (low residual MSE on the held-out IV grid), (b) the fit's
     qualitative shape — negative skew direction and crash-realistic
     left tail — is preserved.  We deliberately do NOT assert
     parameter-by-parameter recovery: a successful "wrong" decomposition
     of the truth into different (SV, jump) splits is acceptable here
     because the consumer (Monte Carlo tail loss) only sees the
     distribution implied by the fit. *)
  let truth : Bates.params =
    { heston =
        { v0 = 0.05; kappa = 2.0; theta = 0.05; sigma = 0.30; rho = -0.5 }
    ; jump = { intensity = 1.5; mean = -0.08; vol_jump = 0.18 }
    }
  in
  let spot = 100.0 and rate = 0.04 in
  let strikes = [| 80.0; 90.0; 100.0; 110.0; 120.0 |] in
  let tenors = [| 30.0 /. 365.0; 90.0 /. 365.0 |] in
  let pts = make_synthetic_points truth ~spot ~rate ~strikes ~tenors in
  Alcotest.(check bool) "enough synthetic points" true (List.length pts >= 8);
  match Bates.calibrate pts ~spot ~rate with
  | None -> Alcotest.fail "calibration should succeed on clean synthetic data"
  | Some fit ->
    (* Pricing-error sanity: re-price the truth-generated IV grid with
       the fit and check the average IV residual is small. *)
    let max_iv_err = ref 0.0 in
    List.iter pts ~f:(fun pt ->
      let f = fwd ~spot ~rate ~tte:pt.tte_years in
      match Bates.implied_vol fit ~f ~k:pt.strike ~tte:pt.tte_years ~rate with
      | Some iv ->
        let err = Float.abs (iv -. pt.iv) in
        if Float.(err > !max_iv_err) then max_iv_err := err
      | None -> max_iv_err := 1.0);
    Alcotest.(check bool) "max IV residual < 0.03" true Float.(!max_iv_err < 0.03);
    (* Skew direction preserved (crash-realistic) *)
    Alcotest.(check bool) "rho sign correct"
      true Float.(fit.heston.rho < 0.0);
    Alcotest.(check bool) "λ in plausible range" true
      Float.(fit.jump.intensity > 0.0 && fit.jump.intensity < 20.0)

(* ── 16. simulate_tail_loss returns negative 1% tail ── *)

let test_simulate_tail_negative () =
  match
    Bates.simulate_tail_loss default_params ~rate:0.05 ~tte:(1.0 /. 252.0)
      ~quantile:0.01 ~n_paths:5_000 ~seed:(Some 42) ()
  with
  | None -> Alcotest.fail "simulate_tail_loss should return a value"
  | Some q01 ->
    Alcotest.(check bool) "1% tail is negative" true Float.(q01 < 0.0);
    (* Plausibility: 1-day 1% tail for equity-like params with crash
       jumps is in roughly [-0.15, -0.005]. *)
    Alcotest.(check bool) "1% tail plausible magnitude" true
      Float.(q01 > -0.30 && q01 < -0.002)

(* ── 17. Higher λ → deeper tail (more negative q01) ── *)

let test_simulate_tail_monotone_in_lambda () =
  let calm =
    { default_params with jump = { default_jump with intensity = 0.5 } }
  in
  let stressed =
    { default_params with jump = { default_jump with intensity = 4.0 } }
  in
  let q_calm =
    Bates.simulate_tail_loss calm ~rate:0.05 ~tte:(1.0 /. 252.0)
      ~quantile:0.01 ~n_paths:8_000 ~seed:(Some 7) ()
  in
  let q_stress =
    Bates.simulate_tail_loss stressed ~rate:0.05 ~tte:(1.0 /. 252.0)
      ~quantile:0.01 ~n_paths:8_000 ~seed:(Some 7) ()
  in
  match q_calm, q_stress with
  | Some qc, Some qs ->
    Alcotest.(check bool) "higher λ → more negative tail" true Float.(qs < qc)
  | _ -> Alcotest.fail "both runs should return a tail"

(* ── 18. Seeded MC is deterministic ─────── *)

let test_simulate_tail_deterministic_seed () =
  let run () =
    Bates.simulate_tail_loss default_params ~rate:0.05 ~tte:(1.0 /. 252.0)
      ~quantile:0.01 ~n_paths:3_000 ~seed:(Some 1234) ()
  in
  match run (), run () with
  | Some a, Some b -> Alcotest.(check (float 1e-12)) "deterministic" a b
  | _ -> Alcotest.fail "both runs should return"

(* ── 19. simulate_tail_loss rejects degenerate args ── *)

let test_simulate_tail_bad_args () =
  let neg_paths =
    Bates.simulate_tail_loss default_params ~rate:0.05 ~tte:0.01
      ~quantile:0.01 ~n_paths:0 ~seed:(Some 1) ()
  in
  Alcotest.(check bool) "n_paths=0 → None" true (Option.is_none neg_paths);
  let bad_q =
    Bates.simulate_tail_loss default_params ~rate:0.05 ~tte:0.01
      ~quantile:0.0 ~n_paths:100 ~seed:(Some 1) ()
  in
  Alcotest.(check bool) "quantile=0 → None" true (Option.is_none bad_q);
  let zero_tte =
    Bates.simulate_tail_loss default_params ~rate:0.05 ~tte:0.0
      ~quantile:0.01 ~n_paths:100 ~seed:(Some 1) ()
  in
  Alcotest.(check bool) "tte=0 → None" true (Option.is_none zero_tte)

(* ── 2026-05-27 outlier-fix tests ────────────── *)

let test_simulate_tail_rejects_implausible_drop () =
  (* Crank vol-of-vol + jump intensity high enough that under
     unbounded calibration the MC simulator might produce paths
     dropping >63% in a day. The -1.0 floor in simulate_tail_loss
     should turn those into None instead of -2.0 or worse. *)
  let extreme_params : Bates.params =
    { heston =
        { v0 = 8.0; kappa = 1.0; theta = 8.0; sigma = 3.5; rho = -0.95 }
    ; jump = { intensity = 15.0; mean = -0.8; vol_jump = 2.8 }
    }
  in
  match
    Bates.simulate_tail_loss extreme_params ~rate:0.05 ~tte:(1.0 /. 252.0)
      ~quantile:0.01 ~n_paths:1_000 ~seed:(Some 42) ()
  with
  | None -> ()  (* expected — extreme params produce a < -1.0 tail *)
  | Some v ->
    (* If returned, it must be physical — never < -1.0 *)
    Alcotest.(check bool) "non-None result must be >= -1.0" true Float.(v >= -1.0)

let test_calibrate_rejects_pathological_sigma_theta () =
  (* Generate a synthetic surface from a Bates with absurd sigma and
     theta. Even though [Bates.implied_vol] will produce SOME IV grid
     and the optimizer will fit something, the final-check should
     reject anything where sigma > 4 or theta > 9, falling back to
     None so the writer falls through to the SVI proxy. *)
  let bad : Bates.params =
    { heston =
        { v0 = 12.0; kappa = 1.0; theta = 15.0; sigma = 6.0; rho = -0.5 }
    ; jump = { intensity = 1.0; mean = -0.1; vol_jump = 0.2 }
    }
  in
  let spot = 100.0 and rate = 0.04 in
  let strikes = [| 80.0; 90.0; 100.0; 110.0; 120.0 |] in
  let tenors = [| 30.0 /. 365.0; 90.0 /. 365.0 |] in
  let pts = make_synthetic_points bad ~spot ~rate ~strikes ~tenors in
  if List.length pts >= 8
  then begin
    match Bates.calibrate pts ~spot ~rate with
    | None -> ()  (* expected if the bounds reject the fit *)
    | Some fit ->
      (* If a fit was accepted, it must respect the new bounds. *)
      Alcotest.(check bool) "fit sigma within bound" true Float.(fit.heston.sigma <= 4.0);
      Alcotest.(check bool) "fit theta within bound" true Float.(fit.heston.theta <= 9.0);
      Alcotest.(check bool) "fit v0 within bound" true Float.(fit.heston.v0 <= 9.0);
      Alcotest.(check bool) "fit vol_jump within bound" true Float.(fit.jump.vol_jump <= 3.0);
      let h = fit.heston in
      Alcotest.(check bool) "Feller satisfied"
        true Float.(2.0 *. h.kappa *. h.theta >= h.sigma *. h.sigma)
  end

let test_calibrate_accepts_normal_equity_surface () =
  (* Sanity: the new bounds shouldn't reject a typical equity-vol
     calibration. The default test surface (v0=0.05, theta=0.05,
     sigma=0.30) is well inside all the bounds. *)
  let truth : Bates.params =
    { heston =
        { v0 = 0.05; kappa = 2.0; theta = 0.05; sigma = 0.30; rho = -0.5 }
    ; jump = { intensity = 1.5; mean = -0.08; vol_jump = 0.18 }
    }
  in
  let spot = 100.0 and rate = 0.04 in
  let strikes = [| 80.0; 90.0; 100.0; 110.0; 120.0 |] in
  let tenors = [| 30.0 /. 365.0; 90.0 /. 365.0 |] in
  let pts = make_synthetic_points truth ~spot ~rate ~strikes ~tenors in
  match Bates.calibrate pts ~spot ~rate with
  | None -> Alcotest.fail "normal equity surface should calibrate"
  | Some _ -> ()

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "bates"
    [ ( "char_fn"
      , [ Alcotest.test_case "phi(0) = 1" `Quick test_char_fn_at_zero
        ; Alcotest.test_case "conjugate symmetry" `Quick
            test_char_fn_conjugate_symmetry
        ; Alcotest.test_case "lambda=0 matches Heston" `Quick
            test_char_fn_no_jumps_equals_heston
        ] )
    ; ( "price"
      , [ Alcotest.test_case "lambda=0 ~= Heston" `Quick
            test_price_no_jumps_matches_heston
        ; Alcotest.test_case "ATM call sane" `Quick test_price_call_atm
        ; Alcotest.test_case "put-call parity" `Quick test_put_call_parity
        ; Alcotest.test_case "OTM put > Heston OTM put" `Quick
            test_jumps_raise_otm_put_vs_heston
        ; Alcotest.test_case "more negative mu_J -> pricier OTM put" `Quick
            test_negative_skew_increases_with_jump_mean
        ; Alcotest.test_case "higher lambda -> pricier OTM put" `Quick
            test_higher_intensity_increases_otm_put
        ] )
    ; ( "implied_vol"
      , [ Alcotest.test_case "ATM positive + plausible" `Quick
            test_implied_vol_atm
        ; Alcotest.test_case "lifts above Heston" `Quick
            test_implied_vol_lifts_above_heston
        ] )
    ; ( "robustness"
      , [ Alcotest.test_case "invalid inputs -> None" `Quick
            test_invalid_inputs_return_none
        ; Alcotest.test_case "of_heston defaults" `Quick test_of_heston_defaults
        ] )
    ; ( "calibrate"
      , [ Alcotest.test_case "too few points -> None" `Quick
            test_calibrate_too_few_points
        ; Alcotest.test_case "synthetic roundtrip" `Slow
            test_calibrate_synthetic_roundtrip
        ] )
    ; ( "simulate_tail_loss"
      , [ Alcotest.test_case "1% tail negative + plausible" `Quick
            test_simulate_tail_negative
        ; Alcotest.test_case "higher lambda -> deeper tail" `Slow
            test_simulate_tail_monotone_in_lambda
        ; Alcotest.test_case "seeded determinism" `Quick
            test_simulate_tail_deterministic_seed
        ; Alcotest.test_case "rejects degenerate args" `Quick
            test_simulate_tail_bad_args
        ; Alcotest.test_case "rejects implausible >63% daily drop" `Slow
            test_simulate_tail_rejects_implausible_drop
        ] )
    ; ( "outlier_bounds_2026_05_27"
      , [ Alcotest.test_case "calibrate rejects pathological sigma/theta" `Slow
            test_calibrate_rejects_pathological_sigma_theta
        ; Alcotest.test_case "calibrate accepts normal equity surface" `Slow
            test_calibrate_accepts_normal_equity_surface
        ] )
    ]
