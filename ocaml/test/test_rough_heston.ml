(** Tests for Rough Heston (El Euch & Rosenbaum 2019) stochastic volatility model.

    Covers Gamma function, fractional Riccati solver, characteristic function,
    pricing, implied vol, calibration, and vol_arb integration.

    Key validation: H=0.5 degeneration to classical Heston at every level. *)

open! Core
open Sibyl_pricing

module C = Stdlib.Complex

(* ── Helpers ─────────────────────────────────── *)

(** Typical rough Heston params with H=0.1 (empirically realistic roughness). *)
let default_rough_params : Rough_heston.params =
  { v0 = 0.04; kappa = 2.0; theta = 0.04; sigma = 0.30; rho = -0.7; h = 0.1 }

(** H=0.5 params — should degenerate to classical Heston. *)
let h_half_params : Rough_heston.params =
  { v0 = 0.04; kappa = 2.0; theta = 0.04; sigma = 0.30; rho = -0.7; h = 0.4999 }

(** Classical Heston equivalent for degeneration tests. *)
let classical_params : Heston.params =
  { v0 = 0.04; kappa = 2.0; theta = 0.04; sigma = 0.30; rho = -0.7 }

let make_vol_point ~strike ~tte_years ~iv =
  let log_m = Float.log (strike /. 100.0) in
  Vol_surface.{ strike; tte_years; iv; log_moneyness = log_m }

let fwd ~spot ~rate ~tte = spot *. Float.exp (rate *. tte)

(* ── 1. Gamma integers ────────────────────────── *)

let test_gamma_integers () =
  (* Gamma(n) = (n-1)! for positive integers *)
  let cases = [ (1.0, 1.0); (2.0, 1.0); (3.0, 2.0); (4.0, 6.0); (5.0, 24.0) ] in
  List.iter cases ~f:(fun (x, expected) ->
    Alcotest.(check (float 1e-10))
      (sprintf "Gamma(%.0f) = %.0f" x expected)
      expected (Math_utils.gamma x))

(* ── 2. Gamma half-integers ───────────────────── *)

let test_gamma_half_integers () =
  let sqrt_pi = Float.sqrt Float.pi in
  (* Gamma(0.5) = sqrt(pi) *)
  Alcotest.(check (float 1e-10)) "Gamma(0.5) = sqrt(pi)"
    sqrt_pi (Math_utils.gamma 0.5);
  (* Gamma(1.5) = sqrt(pi)/2 *)
  Alcotest.(check (float 1e-10)) "Gamma(1.5) = sqrt(pi)/2"
    (sqrt_pi /. 2.0) (Math_utils.gamma 1.5);
  (* Gamma(2.5) = 3*sqrt(pi)/4 *)
  Alcotest.(check (float 1e-10)) "Gamma(2.5) = 3*sqrt(pi)/4"
    (3.0 *. sqrt_pi /. 4.0) (Math_utils.gamma 2.5)

(* ── 3. Riccati D(0) = 0 ─────────────────────── *)

let test_riccati_initial_zero () =
  let d = Rough_heston.solve_fractional_riccati
    default_rough_params ~u:C.{ re = 1.0; im = 0.0 } ~tau:1.0 ~n_steps:100 in
  Alcotest.(check (float 1e-15)) "D(0) re = 0" 0.0 d.(0).re;
  Alcotest.(check (float 1e-15)) "D(0) im = 0" 0.0 d.(0).im

(* ── 4. H=0.5 Riccati matches classical Heston D(T) ── *)

let test_riccati_h_half_matches_heston () =
  (* When H→0.5, alpha→1.0, fractional kernel becomes constant.
     The Volterra equation reduces to the classical Heston ODE for D.
     Compare at the char_fn level. *)
  let u = C.{ re = 1.0; im = 0.0 } in
  let tau = 0.5 in
  let n_steps = 200 in
  let d_rough = Rough_heston.solve_fractional_riccati
    h_half_params ~u ~tau ~n_steps in
  let d_terminal = d_rough.(n_steps) in
  let phi_rough = Rough_heston.char_fn h_half_params ~r:0.05 ~tau ~n_steps u in
  let phi_classical = Heston.char_fn classical_params ~r:0.05 ~tau u in
  Alcotest.(check bool) "D(T) re finite"
    true (Float.is_finite d_terminal.re);
  Alcotest.(check bool) "D(T) im finite"
    true (Float.is_finite d_terminal.im);
  Alcotest.(check bool) "Re[phi] match within 0.01"
    true Float.(Float.abs (phi_rough.re -. phi_classical.re) < 0.01);
  Alcotest.(check bool) "Im[phi] match within 0.01"
    true Float.(Float.abs (phi_rough.im -. phi_classical.im) < 0.01)

(* ── 5. Riccati stability for large u ─────────── *)

let test_riccati_stability () =
  let u = C.{ re = 50.0; im = 0.0 } in
  let d = Rough_heston.solve_fractional_riccati
    default_rough_params ~u ~tau:1.0 ~n_steps:200 in
  (* All values should be finite — no blow-up *)
  Array.iter d ~f:(fun di ->
    Alcotest.(check bool) "D finite"
      true (Float.is_finite di.re && Float.is_finite di.im))

(* ── 6. phi(0) = 1 ───────────────────────────── *)

let test_char_fn_at_zero () =
  let phi = Rough_heston.char_fn default_rough_params ~r:0.05 ~tau:1.0 C.zero in
  Alcotest.(check (float 1e-8)) "Re[phi(0)] = 1" 1.0 phi.re;
  Alcotest.(check (float 1e-8)) "Im[phi(0)] = 0" 0.0 phi.im

(* ── 7. H=0.5 char_fn matches classical Heston ── *)

let test_char_fn_h_half_matches_heston () =
  (* Test with a single u value first to diagnose *)
  let u = C.{ re = 1.0; im = 0.0 } in
  let phi_rough = Rough_heston.char_fn h_half_params ~r:0.05 ~tau:0.5 u in
  let phi_classical = Heston.char_fn classical_params ~r:0.05 ~tau:0.5 u in
  let re_diff = Float.abs (phi_rough.re -. phi_classical.re) in
  let im_diff = Float.abs (phi_rough.im -. phi_classical.im) in
  Alcotest.(check bool) "Re match within 0.01"
    true Float.(re_diff < 0.01);
  Alcotest.(check bool) "Im match within 0.01"
    true Float.(im_diff < 0.01)

(* ── 8. Conjugate symmetry ────────────────────── *)

let test_char_fn_conjugate_symmetry () =
  let u = C.{ re = 1.5; im = 0.0 } in
  let phi_u = Rough_heston.char_fn default_rough_params ~r:0.05 ~tau:0.5 u in
  let phi_neg_u = Rough_heston.char_fn default_rough_params ~r:0.05 ~tau:0.5 (C.neg u) in
  let conj_phi_u = C.conj phi_u in
  Alcotest.(check (float 1e-8)) "Re symmetry" conj_phi_u.re phi_neg_u.re;
  Alcotest.(check (float 1e-8)) "Im symmetry" conj_phi_u.im phi_neg_u.im

(* ── 9. H=0.5 price matches classical Heston ─── *)

let test_price_h_half_matches_heston () =
  let spot = 100.0 and strike = 100.0 and tte = 0.25 and rate = 0.05 in
  let rough_px = Rough_heston.price h_half_params ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Call () in
  let classical_px = Heston.price classical_params ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Call in
  match rough_px, classical_px with
  | Some rp, Some cp ->
    Alcotest.(check bool) "prices match within 1e-2"
      true Float.(Float.abs (rp -. cp) < 1e-2)
  | None, _ -> Alcotest.fail "rough Heston should price"
  | _, None -> Alcotest.fail "classical Heston should price"

(* ── 10. ATM call positive and reasonable ─────── *)

let test_price_call_atm () =
  match Rough_heston.price default_rough_params ~spot:100.0 ~strike:100.0
          ~tte:0.25 ~rate:0.05 ~option_type:Sibyl_contract.Instrument.Call () with
  | None -> Alcotest.fail "ATM call should price"
  | Some px ->
    Alcotest.(check bool) "reasonable ATM call price"
      true Float.(px > 1.0 && px < 20.0)

(* ── 11. Put-call parity ─────────────────────── *)

let test_put_call_parity () =
  let spot = 100.0 and strike = 105.0 and tte = 0.5 and rate = 0.05 in
  let call = Rough_heston.price default_rough_params ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Call () in
  let put = Rough_heston.price default_rough_params ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Put () in
  match call, put with
  | Some c, Some pv ->
    let parity_rhs = spot -. strike *. Float.exp (Float.neg rate *. tte) in
    let diff = Float.abs ((c -. pv) -. parity_rhs) in
    Alcotest.(check bool) "put-call parity holds"
      true Float.(diff < 1e-4)
  | _ -> Alcotest.fail "both call and put should price"

(* ── 12. Deep OTM call → near zero ───────────── *)

let test_price_deep_otm_approaches_zero () =
  match Rough_heston.price default_rough_params ~spot:100.0 ~strike:300.0
          ~tte:0.25 ~rate:0.05 ~option_type:Sibyl_contract.Instrument.Call () with
  | None -> ()  (* None acceptable for extreme OTM *)
  | Some px ->
    Alcotest.(check bool) "deep OTM call near zero"
      true Float.(px < 1.0)

(* ── 13. H=0.5 IVs match classical Heston ────── *)

let test_implied_vol_h_half_matches_heston () =
  let spot = 100.0 and rate = 0.05 and tte = 0.5 in
  let f = fwd ~spot ~rate ~tte in
  let strikes = [ 90.0; 100.0; 110.0 ] in
  List.iter strikes ~f:(fun k ->
    let rough_iv = Rough_heston.implied_vol h_half_params ~f ~k ~tte ~rate () in
    let classical_iv = Heston.implied_vol classical_params ~f ~k ~tte ~rate in
    match rough_iv, classical_iv with
    | Some riv, Some civ ->
      Alcotest.(check bool) (sprintf "IV match K=%.0f within 2 vol pts" k)
        true Float.(Float.abs (riv -. civ) < 0.02)
    | None, _ -> Alcotest.fail (sprintf "rough IV should exist for K=%.0f" k)
    | _, None -> Alcotest.fail (sprintf "classical IV should exist for K=%.0f" k))

(* ── 14. ATM IV positive ─────────────────────── *)

let test_implied_vol_atm_positive () =
  let spot = 100.0 and rate = 0.05 and tte = 1.0 in
  let f = fwd ~spot ~rate ~tte in
  match Rough_heston.implied_vol default_rough_params ~f ~k:spot ~tte ~rate () with
  | None -> Alcotest.fail "ATM IV should exist"
  | Some iv ->
    Alcotest.(check bool) "ATM IV positive" true Float.(iv > 0.0)

(* ── 15. Rougher H → steeper short-term skew ─── *)

let test_implied_vol_rougher_steeper_skew () =
  (* Smaller H produces steeper short-term skew.
     Compare 25-delta put-call IV spread at short maturity. *)
  let spot = 100.0 and rate = 0.05 and tte = 0.1 in
  let f = fwd ~spot ~rate ~tte in
  let rough_params = { default_rough_params with h = 0.1 } in
  let smooth_params = { default_rough_params with h = 0.4 } in
  let skew p =
    let put_iv = Rough_heston.implied_vol p ~f ~k:90.0 ~tte ~rate () in
    let call_iv = Rough_heston.implied_vol p ~f ~k:110.0 ~tte ~rate () in
    match put_iv, call_iv with
    | Some piv, Some civ -> Some (piv -. civ)
    | _ -> None
  in
  match skew rough_params, skew smooth_params with
  | Some rough_skew, Some smooth_skew ->
    Alcotest.(check bool) "rougher H gives steeper skew"
      true Float.(rough_skew > smooth_skew)
  | _ -> Alcotest.fail "all IVs should exist for skew comparison"

(* ── 16. Term structure flattening ────────────── *)

let test_implied_vol_term_structure () =
  (* With high v0 relative to theta and rough dynamics,
     short-term ATM vol > long-term ATM vol (mean reversion). *)
  let p = { default_rough_params with v0 = 0.09; theta = 0.04 } in
  let spot = 100.0 and rate = 0.05 in
  let short_tte = 0.1 in
  let long_tte = 2.0 in
  let f_short = fwd ~spot ~rate ~tte:short_tte in
  let f_long = fwd ~spot ~rate ~tte:long_tte in
  let iv_short = Rough_heston.implied_vol p ~f:f_short ~k:spot ~tte:short_tte ~rate () in
  let iv_long = Rough_heston.implied_vol p ~f:f_long ~k:spot ~tte:long_tte ~rate () in
  match iv_short, iv_long with
  | Some s, Some l ->
    Alcotest.(check bool) "short-term ATM vol > long-term ATM vol"
      true Float.(s > l)
  | _ -> Alcotest.fail "both IVs should exist"

(* ── 17. Calibrate synthetic roundtrip ────────── *)

let test_calibrate_synthetic_roundtrip () =
  (* Generate vol points from known rough Heston params,
     calibrate back, verify IV reproduction within 3 vol points.
     (6-param is harder than 5-param so wider tolerance.) *)
  let true_params = { Rough_heston.v0 = 0.04; kappa = 2.0; theta = 0.04;
                       sigma = 0.30; rho = -0.5; h = 0.15 } in
  let spot = 100.0 in
  let rate = 0.05 in
  let strikes = [| 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0 |] in
  let tte = 0.5 in
  let f = fwd ~spot ~rate ~tte in
  let points = Array.to_list (Array.filter_map strikes ~f:(fun k ->
    match Rough_heston.implied_vol true_params ~f ~k ~tte ~rate ~n_steps:200 () with
    | Some iv ->
      let log_m = Float.log (k /. spot) in
      Some Vol_surface.{ strike = k; tte_years = tte; iv; log_moneyness = log_m }
    | None -> None))
  in
  Alcotest.(check bool) "enough points generated"
    true (List.length points >= 6);
  match Rough_heston.calibrate points ~spot ~rate with
  | None -> Alcotest.fail "calibration should succeed on synthetic data"
  | Some fitted ->
    let max_iv_err = ref 0.0 in
    List.iter points ~f:(fun pt ->
      let fwd_pt = spot *. Float.exp (rate *. pt.tte_years) in
      match Rough_heston.implied_vol fitted ~f:fwd_pt ~k:pt.strike ~tte:pt.tte_years ~rate () with
      | Some model_iv ->
        let err = Float.abs (model_iv -. pt.iv) in
        if Float.(err > !max_iv_err) then max_iv_err := err
      | None -> max_iv_err := 1.0);
    Alcotest.(check bool) "fitted IVs match input within 3 vol points"
      true Float.(!max_iv_err < 0.03)

(* ── 18. Calibrate too few points → None ──────── *)

let test_calibrate_too_few_points () =
  let points = [
    make_vol_point ~strike:90.0 ~tte_years:0.5 ~iv:0.22;
    make_vol_point ~strike:95.0 ~tte_years:0.5 ~iv:0.21;
    make_vol_point ~strike:100.0 ~tte_years:0.5 ~iv:0.20;
    make_vol_point ~strike:105.0 ~tte_years:0.5 ~iv:0.21;
    make_vol_point ~strike:110.0 ~tte_years:0.5 ~iv:0.22;
  ] in
  match Rough_heston.calibrate points ~spot:100.0 ~rate:0.05 with
  | None -> ()
  | Some _ -> Alcotest.fail "should return None for < 6 points"

(* ── 19. Calibrate bad data → None ────────────── *)

let test_calibrate_bad_data () =
  let points = [
    make_vol_point ~strike:80.0 ~tte_years:0.5 ~iv:0.01;
    make_vol_point ~strike:85.0 ~tte_years:0.5 ~iv:5.00;
    make_vol_point ~strike:90.0 ~tte_years:0.5 ~iv:0.02;
    make_vol_point ~strike:100.0 ~tte_years:0.5 ~iv:3.00;
    make_vol_point ~strike:110.0 ~tte_years:0.5 ~iv:0.01;
    make_vol_point ~strike:120.0 ~tte_years:0.5 ~iv:4.00;
  ] in
  match Rough_heston.calibrate points ~spot:100.0 ~rate:0.05 with
  | None -> ()
  | Some _ -> Alcotest.fail "should return None for bad data"

(* ── 20. Vol arb with Rough_heston surface_model ── *)

let test_vol_arb_rough_heston_mode () =
  let btc_perp = Sibyl_contract.Instrument.Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit } in
  let config : Sibyl_trading.Vol_arb.config =
    { entry_z = 2.0; exit_z = 0.5; max_lots = 5; refit_ticks = 10
    ; instrument = btc_perp; rate = 0.05; surface_model = Rough_heston } in
  let state = Sibyl_trading.Vol_arb.create config ~spot_price:95000.0 in
  Alcotest.(check bool) "no rough Heston surface"
    true (Option.is_none state.rough_heston_surface);
  Alcotest.(check bool) "no SVI surface"
    true (Option.is_none state.surface);
  Alcotest.(check bool) "no SABR surface"
    true (Option.is_none state.sabr_surface);
  Alcotest.(check bool) "no Heston surface"
    true (Option.is_none state.heston_surface)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "rough_heston"
    [ ( "gamma"
      , [ Alcotest.test_case "integers" `Quick test_gamma_integers
        ; Alcotest.test_case "half_integers" `Quick test_gamma_half_integers
        ] )
    ; ( "riccati"
      , [ Alcotest.test_case "initial_zero" `Quick test_riccati_initial_zero
        ; Alcotest.test_case "h_half_matches_heston" `Quick test_riccati_h_half_matches_heston
        ; Alcotest.test_case "stability" `Quick test_riccati_stability
        ] )
    ; ( "char_fn"
      , [ Alcotest.test_case "at_zero" `Quick test_char_fn_at_zero
        ; Alcotest.test_case "h_half_matches_heston" `Quick test_char_fn_h_half_matches_heston
        ; Alcotest.test_case "conjugate_symmetry" `Quick test_char_fn_conjugate_symmetry
        ] )
    ; ( "price"
      , [ Alcotest.test_case "h_half_matches_heston" `Quick test_price_h_half_matches_heston
        ; Alcotest.test_case "call_atm" `Quick test_price_call_atm
        ; Alcotest.test_case "put_call_parity" `Quick test_put_call_parity
        ; Alcotest.test_case "deep_otm_approaches_zero" `Quick test_price_deep_otm_approaches_zero
        ] )
    ; ( "implied_vol"
      , [ Alcotest.test_case "h_half_matches_heston" `Quick test_implied_vol_h_half_matches_heston
        ; Alcotest.test_case "atm_positive" `Quick test_implied_vol_atm_positive
        ; Alcotest.test_case "rougher_steeper_skew" `Quick test_implied_vol_rougher_steeper_skew
        ; Alcotest.test_case "term_structure" `Quick test_implied_vol_term_structure
        ] )
    ; ( "calibrate"
      , [ Alcotest.test_case "synthetic_roundtrip" `Quick test_calibrate_synthetic_roundtrip
        ; Alcotest.test_case "too_few_points" `Quick test_calibrate_too_few_points
        ; Alcotest.test_case "bad_data" `Quick test_calibrate_bad_data
        ] )
    ; ( "integration"
      , [ Alcotest.test_case "vol_arb_rough_heston_mode" `Quick test_vol_arb_rough_heston_mode
        ] )
    ]
