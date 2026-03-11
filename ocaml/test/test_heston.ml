(** Tests for Heston (1993) stochastic volatility model.

    Covers characteristic function properties, pricing, implied vol,
    calibration, and vol_arb integration. *)

open! Core
open Sibyl_pricing

module C = Stdlib.Complex

(* ── Helpers ─────────────────────────────────── *)

(** Typical equity-like Heston params.
    Feller condition: 2*kappa*theta = 2*2*0.04 = 0.16 > 0.09 = sigma^2. *)
let default_params : Heston.params =
  { v0 = 0.04; kappa = 2.0; theta = 0.04; sigma = 0.30; rho = -0.7 }

let make_vol_point ~strike ~tte_years ~iv =
  let log_m = Float.log (strike /. 100.0) in
  Vol_surface.{ strike; tte_years; iv; log_moneyness = log_m }

(** Compute forward from spot: F = S * exp(r*T). *)
let fwd ~spot ~rate ~tte = spot *. Float.exp (rate *. tte)

(* ── 1. Characteristic function: phi(0) = 1 ─── *)

let test_char_fn_at_zero () =
  let phi = Heston.char_fn default_params ~r:0.05 ~tau:1.0 C.zero in
  Alcotest.(check (float 1e-10)) "Re[phi(0)] = 1" 1.0 phi.re;
  Alcotest.(check (float 1e-10)) "Im[phi(0)] = 0" 0.0 phi.im

(* ── 2. phi(-i) = exp(r*T) (forward price property) ── *)

let test_char_fn_pure_imaginary () =
  let r = 0.05 in
  let tau = 1.0 in
  let u = C.{ re = 0.0; im = -1.0 } in
  let phi = Heston.char_fn default_params ~r ~tau u in
  let expected = Float.exp (r *. tau) in
  Alcotest.(check (float 1e-6)) "Re[phi(-i)] = exp(rT)" expected phi.re;
  Alcotest.(check (float 1e-6)) "Im[phi(-i)] ≈ 0" 0.0 phi.im

(* ── 3. Conjugate symmetry: phi(-u) = conj(phi(u)) ── *)

let test_char_fn_conjugate_symmetry () =
  let u = C.{ re = 1.5; im = 0.0 } in
  let phi_u = Heston.char_fn default_params ~r:0.05 ~tau:0.5 u in
  let phi_neg_u = Heston.char_fn default_params ~r:0.05 ~tau:0.5 (C.neg u) in
  let conj_phi_u = C.conj phi_u in
  Alcotest.(check (float 1e-8)) "Re symmetry" conj_phi_u.re phi_neg_u.re;
  Alcotest.(check (float 1e-8)) "Im symmetry" conj_phi_u.im phi_neg_u.im

(* ── 4. Price call ATM ──────────────────────── *)

let test_price_call_atm () =
  match Heston.price default_params ~spot:100.0 ~strike:100.0 ~tte:0.25
          ~rate:0.05 ~option_type:Sibyl_contract.Instrument.Call with
  | None -> Alcotest.fail "ATM call should price"
  | Some px ->
    (* ATM call with vol ≈ 0.20, T=0.25: roughly 0.4*0.2*0.5*100 ≈ 4.0 *)
    Alcotest.(check bool) "reasonable ATM call price"
      true Float.(px > 1.0 && px < 20.0)

(* ── 5. Put-call parity ──────────────────────── *)

let test_put_call_parity () =
  let spot = 100.0 and strike = 105.0 and tte = 0.5 and rate = 0.05 in
  let call = Heston.price default_params ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Call in
  let put = Heston.price default_params ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Put in
  match call, put with
  | Some c, Some pv ->
    let parity_rhs = spot -. strike *. Float.exp (Float.neg rate *. tte) in
    let diff = Float.abs ((c -. pv) -. parity_rhs) in
    Alcotest.(check bool) "put-call parity holds"
      true Float.(diff < 1e-6)
  | _ -> Alcotest.fail "both call and put should price"

(* ── 6. sigma→0 reduces to BS (deterministic vol) ── *)

let test_price_zero_vol_of_vol () =
  (* sigma small means vol is nearly deterministic at sqrt(v0).
     Use sigma=0.01 (not 1e-10) to avoid sigma^2 numerical blow-up in char_fn. *)
  let p = { Heston.v0 = 0.04; kappa = 2.0; theta = 0.04;
            sigma = 0.01; rho = -0.5 } in
  let spot = 100.0 and strike = 100.0 and tte = 0.5 and rate = 0.05 in
  match Heston.price p ~spot ~strike ~tte ~rate
          ~option_type:Sibyl_contract.Instrument.Call with
  | None -> Alcotest.fail "should price with small sigma"
  | Some heston_px ->
    let vol = Float.sqrt p.v0 in
    let bs_params = Black_scholes.{ spot; strike; tte; vol; rate;
                                     option_type = Call } in
    (match Black_scholes.price bs_params with
     | Error _ -> Alcotest.fail "BS should price"
     | Ok bs_px ->
       let diff = Float.abs (heston_px -. bs_px) in
       Alcotest.(check bool) "Heston(small sigma) ≈ BS"
         true Float.(diff < 0.50))

(* ── 7. Deep ITM call ≈ intrinsic ─────────── *)

let test_price_deep_itm_call () =
  let spot = 100.0 and strike = 50.0 and tte = 0.25 and rate = 0.05 in
  match Heston.price default_params ~spot ~strike ~tte ~rate
          ~option_type:Sibyl_contract.Instrument.Call with
  | None -> Alcotest.fail "deep ITM should price"
  | Some px ->
    let intrinsic = spot -. strike *. Float.exp (Float.neg rate *. tte) in
    Alcotest.(check bool) "deep ITM ≥ intrinsic"
      true Float.(px >= intrinsic *. 0.99)

(* ── 8. Deep OTM call → near zero ────────── *)

let test_price_deep_otm_call () =
  let spot = 100.0 and strike = 300.0 and tte = 0.25 and rate = 0.05 in
  match Heston.price default_params ~spot ~strike ~tte ~rate
          ~option_type:Sibyl_contract.Instrument.Call with
  | None -> ()  (* None is acceptable for extreme OTM *)
  | Some px ->
    Alcotest.(check bool) "deep OTM call near zero"
      true Float.(px < 1.0)

(* ── 9. ATM IV close to sqrt(theta) ──────── *)

let test_implied_vol_atm () =
  (* For well-mean-reverted params, ATM IV ≈ sqrt(theta).
     implied_vol takes f (forward) and k (strike).  For spot-ATM, use k=spot.
     Internally it converts f→spot = f*exp(-rT), so k=spot gives ATM pricing. *)
  let p = { Heston.v0 = 0.04; kappa = 5.0; theta = 0.04;
            sigma = 0.30; rho = -0.5 } in
  let spot = 100.0 and rate = 0.05 and tte = 1.0 in
  let f = fwd ~spot ~rate ~tte in
  match Heston.implied_vol p ~f ~k:spot ~tte ~rate with
  | None -> Alcotest.fail "ATM IV should exist"
  | Some iv ->
    let expected = Float.sqrt p.theta in
    Alcotest.(check bool) "ATM IV near sqrt(theta)"
      true Float.(Float.abs (iv -. expected) < 0.05)

(* ── 10. Negative rho → OTM put IV > OTM call IV ── *)

let test_implied_vol_skew () =
  (* Negative rho → downside strikes have higher IV than upside.
     Use strikes symmetric around spot. *)
  let p = { Heston.v0 = 0.04; kappa = 2.0; theta = 0.04;
            sigma = 0.50; rho = -0.7 } in
  let spot = 100.0 and rate = 0.05 and tte = 0.5 in
  let f = fwd ~spot ~rate ~tte in
  let put_iv = Heston.implied_vol p ~f ~k:90.0 ~tte ~rate in
  let call_iv = Heston.implied_vol p ~f ~k:110.0 ~tte ~rate in
  match put_iv, call_iv with
  | Some piv, Some civ ->
    Alcotest.(check bool) "negative skew: put IV > call IV"
      true Float.(piv > civ)
  | _ -> Alcotest.fail "both IVs should exist"

(* ── 11. Both wings higher than ATM (smile) ── *)

let test_implied_vol_smile () =
  (* High sigma + rho=0 creates a symmetric smile.
     The Heston smile minimum is slightly right of spot-ATM, so use
     wide strikes (80/120) to ensure both wings are clearly elevated. *)
  let p = { Heston.v0 = 0.04; kappa = 2.0; theta = 0.04;
            sigma = 0.50; rho = 0.0 } in
  let spot = 100.0 and rate = 0.05 and tte = 1.0 in
  let f = fwd ~spot ~rate ~tte in
  let atm = Heston.implied_vol p ~f ~k:spot ~tte ~rate in
  let left = Heston.implied_vol p ~f ~k:80.0 ~tte ~rate in
  let right = Heston.implied_vol p ~f ~k:120.0 ~tte ~rate in
  match atm, left, right with
  | Some a, Some l, Some r ->
    Alcotest.(check bool) "left wing > ATM" true Float.(l > a);
    Alcotest.(check bool) "right wing > ATM" true Float.(r > a)
  | _ -> Alcotest.fail "all three IVs should exist"

(* ── 12. Flat vol when sigma small ─────────── *)

let test_implied_vol_flat_when_sigma_small () =
  (* Small sigma = near-deterministic vol → flat smile.
     Use strikes centered around spot, not forward. *)
  let p = { Heston.v0 = 0.04; kappa = 2.0; theta = 0.04;
            sigma = 0.01; rho = -0.5 } in
  let spot = 100.0 and rate = 0.05 and tte = 1.0 in
  let f = fwd ~spot ~rate ~tte in
  let iv_90 = Heston.implied_vol p ~f ~k:90.0 ~tte ~rate in
  let iv_atm = Heston.implied_vol p ~f ~k:spot ~tte ~rate in
  let iv_110 = Heston.implied_vol p ~f ~k:110.0 ~tte ~rate in
  match iv_90, iv_atm, iv_110 with
  | Some a, Some b, Some c ->
    (* All should be roughly sqrt(v0) = 0.20 *)
    Alcotest.(check bool) "90 near ATM" true Float.(Float.abs (a -. b) < 0.02);
    Alcotest.(check bool) "110 near ATM" true Float.(Float.abs (c -. b) < 0.02)
  | _ -> Alcotest.fail "all IVs should exist for small sigma"

(* ── 13. IV always positive ──────────────── *)

let test_implied_vol_positive () =
  let spot = 100.0 and rate = 0.05 and tte = 1.0 in
  let f = fwd ~spot ~rate ~tte in
  let strikes = [ 50.0; 75.0; 90.0; 100.0; 110.0; 130.0; 200.0 ] in
  List.iter strikes ~f:(fun k ->
    match Heston.implied_vol default_params ~f ~k ~tte ~rate with
    | None -> ()  (* None acceptable for extreme strikes *)
    | Some iv ->
      Alcotest.(check bool) (sprintf "IV positive for K=%.0f" k)
        true Float.(iv > 0.0))

(* ── 14. Invalid inputs → None ──────────── *)

let test_implied_vol_invalid_inputs () =
  let p = default_params in
  let r1 = Heston.implied_vol p ~f:100.0 ~k:100.0 ~tte:0.0 ~rate:0.05 in
  Alcotest.(check bool) "tte=0 → None" true (Option.is_none r1);
  let r2 = Heston.implied_vol p ~f:100.0 ~k:(-1.0) ~tte:1.0 ~rate:0.05 in
  Alcotest.(check bool) "strike<0 → None" true (Option.is_none r2);
  let r3 = Heston.implied_vol p ~f:0.0 ~k:100.0 ~tte:1.0 ~rate:0.05 in
  Alcotest.(check bool) "f=0 → None" true (Option.is_none r3)

(* ── 15. Calibrate synthetic roundtrip ────── *)

let test_calibrate_synthetic_roundtrip () =
  (* Generate vol points from known Heston params, calibrate, and verify
     the fitted model reproduces the input IVs (not individual params —
     different Heston param sets can produce near-identical vol surfaces). *)
  let true_params = { Heston.v0 = 0.04; kappa = 2.0; theta = 0.04;
                       sigma = 0.30; rho = -0.5 } in
  let spot = 100.0 in
  let rate = 0.05 in
  let strikes = [| 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0 |] in
  let tte = 0.5 in
  let f = fwd ~spot ~rate ~tte in
  let points = Array.to_list (Array.filter_map strikes ~f:(fun k ->
    match Heston.implied_vol true_params ~f ~k ~tte ~rate with
    | Some iv ->
      let log_m = Float.log (k /. spot) in
      Some Vol_surface.{ strike = k; tte_years = tte; iv; log_moneyness = log_m }
    | None -> None))
  in
  Alcotest.(check bool) "enough points generated"
    true (List.length points >= 5);
  match Heston.calibrate points ~spot ~rate with
  | None -> Alcotest.fail "calibration should succeed on synthetic data"
  | Some fitted ->
    (* Check that fitted model reproduces input IVs within tolerance *)
    let max_iv_err = ref 0.0 in
    List.iter points ~f:(fun pt ->
      let fwd_pt = spot *. Float.exp (rate *. pt.tte_years) in
      match Heston.implied_vol fitted ~f:fwd_pt ~k:pt.strike ~tte:pt.tte_years ~rate with
      | Some model_iv ->
        let err = Float.abs (model_iv -. pt.iv) in
        if Float.(err > !max_iv_err) then max_iv_err := err
      | None -> max_iv_err := 1.0);
    Alcotest.(check bool) "fitted IVs match input within 2 vol points"
      true Float.(!max_iv_err < 0.02);
    Alcotest.(check bool) "rho sign correct"
      true Float.(fitted.rho < 0.0)

(* ── 16. Calibrate too few points → None ── *)

let test_calibrate_too_few_points () =
  let points = [
    make_vol_point ~strike:90.0 ~tte_years:0.5 ~iv:0.22;
    make_vol_point ~strike:100.0 ~tte_years:0.5 ~iv:0.20;
    make_vol_point ~strike:110.0 ~tte_years:0.5 ~iv:0.21;
    make_vol_point ~strike:115.0 ~tte_years:0.5 ~iv:0.22;
  ] in
  match Heston.calibrate points ~spot:100.0 ~rate:0.05 with
  | None -> ()
  | Some _ -> Alcotest.fail "should return None for < 5 points"

(* ── 17. Calibrate bad data → None ────────── *)

let test_calibrate_bad_data () =
  let points = [
    make_vol_point ~strike:80.0 ~tte_years:0.5 ~iv:0.01;
    make_vol_point ~strike:90.0 ~tte_years:0.5 ~iv:5.00;
    make_vol_point ~strike:100.0 ~tte_years:0.5 ~iv:0.02;
    make_vol_point ~strike:110.0 ~tte_years:0.5 ~iv:3.00;
    make_vol_point ~strike:120.0 ~tte_years:0.5 ~iv:0.01;
  ] in
  match Heston.calibrate points ~spot:100.0 ~rate:0.05 with
  | None -> ()
  | Some _ -> Alcotest.fail "should return None for bad data"

(* ── 18. Vol arb with Heston surface_model ── *)

let test_vol_arb_heston_mode () =
  let btc_perp = Sibyl_contract.Instrument.Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit } in
  let config : Sibyl_trading.Vol_arb.config =
    { entry_z = 2.0; exit_z = 0.5; max_lots = 5; refit_ticks = 10
    ; instrument = btc_perp; rate = 0.05; surface_model = Heston } in
  let state = Sibyl_trading.Vol_arb.create config ~spot_price:95000.0 in
  Alcotest.(check bool) "no Heston surface" true (Option.is_none state.heston_surface);
  Alcotest.(check bool) "no SVI surface" true (Option.is_none state.surface);
  Alcotest.(check bool) "no SABR surface" true (Option.is_none state.sabr_surface)

(* ── Rho pinning triggers at |rho| > 0.95 ── *)
let test_rho_pinning () =
  let extreme_params = { Heston.v0 = 0.04; kappa = 2.0; theta = 0.04;
                          sigma = 0.30; rho = -0.98 } in
  let spot = 100.0 and rate = 0.05 and tte = 0.5 in
  let f = fwd ~spot ~rate ~tte in
  let strikes = [| 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0 |] in
  let points = Array.to_list (Array.filter_map strikes ~f:(fun k ->
    match Heston.implied_vol extreme_params ~f ~k ~tte ~rate with
    | Some iv ->
      let log_m = Float.log (k /. spot) in
      Some Vol_surface.{ strike = k; tte_years = tte; iv; log_moneyness = log_m }
    | None -> None)) in
  match Heston.calibrate points ~spot ~rate with
  | None -> ()
  | Some fitted ->
    Alcotest.(check bool) "|rho| <= 0.91" true Float.(Float.abs fitted.rho <= 0.91)

(* ── No pinning for moderate rho ── *)
let test_no_pinning_moderate () =
  let true_params = { Heston.v0 = 0.04; kappa = 2.0; theta = 0.04;
                       sigma = 0.30; rho = -0.5 } in
  let spot = 100.0 and rate = 0.05 and tte = 0.5 in
  let f = fwd ~spot ~rate ~tte in
  let strikes = [| 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0 |] in
  let points = Array.to_list (Array.filter_map strikes ~f:(fun k ->
    match Heston.implied_vol true_params ~f ~k ~tte ~rate with
    | Some iv ->
      let log_m = Float.log (k /. spot) in
      Some Vol_surface.{ strike = k; tte_years = tte; iv; log_moneyness = log_m }
    | None -> None)) in
  match Heston.calibrate points ~spot ~rate with
  | None -> Alcotest.fail "should succeed"
  | Some fitted ->
    Alcotest.(check bool) "moderate rho" true Float.(Float.abs fitted.rho < 0.91)

(* ── Long maturity pricing ── *)
let test_price_long_maturity () =
  match Heston.price default_params ~spot:100.0 ~strike:100.0 ~tte:5.0
          ~rate:0.05 ~option_type:Sibyl_contract.Instrument.Call with
  | None -> Alcotest.fail "long maturity should price"
  | Some px ->
    Alcotest.(check bool) "positive" true Float.(px > 0.0);
    Alcotest.(check bool) "reasonable" true Float.(px < 200.0)

(* ── Continuity at tau=2.0 threshold ── *)
let test_price_continuity_threshold () =
  let spot = 100.0 and strike = 100.0 and rate = 0.05 in
  let p1 = Heston.price default_params ~spot ~strike ~tte:1.99
    ~rate ~option_type:Sibyl_contract.Instrument.Call in
  let p2 = Heston.price default_params ~spot ~strike ~tte:2.01
    ~rate ~option_type:Sibyl_contract.Instrument.Call in
  match p1, p2 with
  | Some a, Some b ->
    Alcotest.(check bool) "continuous" true Float.(Float.abs (a -. b) < 1.0)
  | _ -> Alcotest.fail "both should price"

(* ── KJ matches standard for short tau ── *)
let test_kj_matches_standard () =
  let spot = 100.0 and strike = 100.0 and tte = 0.5 and rate = 0.05 in
  let standard = Heston.price default_params ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Call in
  let kj = Heston.price_kj default_params ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Call in
  match standard, kj with
  | Some a, Some b ->
    Alcotest.(check bool) "KJ ≈ standard" true Float.(Float.abs (a -. b) < 0.01)
  | _ -> Alcotest.fail "both should price"

(* ── Long maturity put-call parity ── *)
let test_long_put_call_parity () =
  let spot = 100.0 and strike = 105.0 and tte = 5.0 and rate = 0.03 in
  let call = Heston.price default_params ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Call in
  let put = Heston.price default_params ~spot ~strike ~tte ~rate
    ~option_type:Sibyl_contract.Instrument.Put in
  match call, put with
  | Some c, Some pv ->
    let parity_rhs = spot -. strike *. Float.exp (Float.neg rate *. tte) in
    Alcotest.(check bool) "parity" true Float.(Float.abs ((c -. pv) -. parity_rhs) < 0.10)
  | _ -> Alcotest.fail "both should price"

(* ── High vol-of-vol stress test ── *)
let test_high_volvol_long () =
  let p = { Heston.v0 = 0.04; kappa = 2.0; theta = 0.04;
            sigma = 1.0; rho = -0.7 } in
  match Heston.price p ~spot:100.0 ~strike:100.0 ~tte:5.0
          ~rate:0.05 ~option_type:Sibyl_contract.Instrument.Call with
  | None -> ()
  | Some px ->
    Alcotest.(check bool) "positive" true Float.(px > 0.0)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "heston"
    [ ( "char_fn"
      , [ Alcotest.test_case "at_zero" `Quick test_char_fn_at_zero
        ; Alcotest.test_case "pure_imaginary" `Quick test_char_fn_pure_imaginary
        ; Alcotest.test_case "conjugate_symmetry" `Quick test_char_fn_conjugate_symmetry
        ] )
    ; ( "price"
      , [ Alcotest.test_case "call_atm" `Quick test_price_call_atm
        ; Alcotest.test_case "put_call_parity" `Quick test_put_call_parity
        ; Alcotest.test_case "zero_vol_of_vol" `Quick test_price_zero_vol_of_vol
        ; Alcotest.test_case "deep_itm_call" `Quick test_price_deep_itm_call
        ; Alcotest.test_case "deep_otm_call" `Quick test_price_deep_otm_call
        ] )
    ; ( "implied_vol"
      , [ Alcotest.test_case "atm" `Quick test_implied_vol_atm
        ; Alcotest.test_case "skew" `Quick test_implied_vol_skew
        ; Alcotest.test_case "smile" `Quick test_implied_vol_smile
        ; Alcotest.test_case "flat_sigma_small" `Quick test_implied_vol_flat_when_sigma_small
        ; Alcotest.test_case "positive" `Quick test_implied_vol_positive
        ; Alcotest.test_case "invalid_inputs" `Quick test_implied_vol_invalid_inputs
        ] )
    ; ( "calibrate"
      , [ Alcotest.test_case "synthetic_roundtrip" `Quick test_calibrate_synthetic_roundtrip
        ; Alcotest.test_case "too_few_points" `Quick test_calibrate_too_few_points
        ; Alcotest.test_case "bad_data" `Quick test_calibrate_bad_data
        ] )
    ; ( "rho_pinning"
      , [ Alcotest.test_case "pinning_extreme" `Quick test_rho_pinning
        ; Alcotest.test_case "no_pinning_moderate" `Quick test_no_pinning_moderate
        ] )
    ; ( "long_maturity"
      , [ Alcotest.test_case "prices_5y" `Quick test_price_long_maturity
        ; Alcotest.test_case "continuity_2y" `Quick test_price_continuity_threshold
        ; Alcotest.test_case "put_call_parity_5y" `Quick test_long_put_call_parity
        ; Alcotest.test_case "high_volvol" `Quick test_high_volvol_long
        ] )
    ; ( "kahl_jackel"
      , [ Alcotest.test_case "matches_standard" `Quick test_kj_matches_standard
        ] )
    ; ( "integration"
      , [ Alcotest.test_case "vol_arb_heston_mode" `Quick test_vol_arb_heston_mode
        ] )
    ]
