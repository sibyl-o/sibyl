(** Cross-model & no-arbitrage invariant tests for the pricing library.

    [test_pricing_properties.ml] covers Black-Scholes invariants. The
    stochastic-vol models (Heston, Bates, Rough-Heston, SABR) and the BAW
    American pricer have *vector* tests against Python golden values — but
    vector tests only confirm two implementations AGREE at fixed points; if
    both are wrong they still agree. Most of these assert model-TRUTH that holds
    for any arbitrage-free price, catching a class of bug the golden vectors
    cannot:

    1. Degeneracy limits (the strongest checks): Bates with jump intensity λ=0
       MUST equal Heston exactly (the jump CF collapses to 1), and Rough-Heston
       → classical Heston as the Hurst exponent h → 0.5.
    2. American ≥ European, and early-exercise premium ≥ 0 (BAW).
    3. No-arbitrage call bounds: max(0, S - K·e^(-rT)) ≤ C ≤ S (a loose smoke check).
    4. BS gamma ≥ 0 for long options (a gap in the existing BS property suite)
       and BS implied-vol round-trips (price → IV → original vol).

    Put-call parity is ALSO checked (Heston, Rough-Heston), but note these
    pricers derive the put as call − (S − K·e^(-rT)), so C − P = parity_rhs holds
    BY CONSTRUCTION: the parity cases guard the put-derivation path and
    finiteness, NOT model pricing (a mispriced call cannot fail them — the
    genuine model-truth checks are the degeneracy/ordering/gamma/round-trip ones).

    Each property is checked over ~50-100 random plausible parameterisations.
    Pricing routines that return [None]/[Error] on a degenerate draw are
    skipped (not counted as failures) — these tests assert invariants on the
    valid domain, not input validation. *)

open! Core

module BS = Sibyl_pricing.Black_scholes
module Heston = Sibyl_pricing.Heston
module Bates = Sibyl_pricing.Bates
module Rough_heston = Sibyl_pricing.Rough_heston
module Sabr = Sibyl_pricing.Sabr
module American = Sibyl_pricing.American
module I = Sibyl_contract.Instrument

(* ── Random sampling ─────────────────────────────────────── *)

let seed = Random.State.make [| 0x5EED; 0xC0FFEE |]
let rand lo hi = lo +. Random.State.float seed (hi -. lo)
let pick_type () = if Random.State.bool seed then I.Call else I.Put

type market =
  { spot : float
  ; strike : float
  ; tte : float
  ; rate : float
  }

(* Strike within ±25% of spot, positive carry so the BAW domain is valid. *)
let random_market () =
  let spot = rand 20.0 400.0 in
  { spot
  ; strike = spot *. rand 0.75 1.25
  ; tte = rand 0.05 1.5
  ; rate = rand 0.005 0.08
  }

(* Sane Heston draw: positive variances, bounded vol-of-vol, negative skew. *)
let random_heston () : Heston.params =
  { v0 = rand 0.01 0.20
  ; kappa = rand 0.5 4.0
  ; theta = rand 0.01 0.20
  ; sigma = rand 0.10 0.60
  ; rho = rand (-0.90) 0.10
  }

let random_sabr () : Sabr.params =
  { alpha = rand 0.05 0.60; rho = rand (-0.70) 0.30; nu = rand 0.05 1.00 }

(** Run [f] over [n] random draws. [f] returns [Ok ()] (pass), [Error msg]
    (invariant violated), or raises to skip nothing — None/Error pricing draws
    should be returned as [Ok ()] by [f]. Reports the first failure with its
    message and the total failure count. *)
let for_all ~n ~f =
  let fails = ref 0 in
  let first = ref None in
  for _ = 1 to n do
    match f () with
    | Ok () -> ()
    | Error msg ->
      incr fails;
      if Option.is_none !first then first := Some msg
  done;
  match !first with
  | None -> ()
  | Some msg -> Alcotest.failf "%d/%d draws violated invariant; first: %s" !fails n msg

let parity_rhs (m : market) = m.spot -. (m.strike *. Float.exp (-.m.rate *. m.tte))

(* ── Heston ──────────────────────────────────────────────── *)

let heston_price (hp : Heston.params) (m : market) ot =
  Heston.price hp ~spot:m.spot ~strike:m.strike ~tte:m.tte ~rate:m.rate ~option_type:ot

(* NB: Heston derives the put as call - (S - K*df), so C - P = parity_rhs holds
   by construction — this guards the put-derivation + finiteness, not pricing. *)
let test_heston_parity () =
  for_all ~n:80 ~f:(fun () ->
    let m = random_market () and hp = random_heston () in
    match heston_price hp m I.Call, heston_price hp m I.Put with
    | Some c, Some p ->
      let lhs = c -. p in
      let rhs = parity_rhs m in
      let d = Float.abs (lhs -. rhs) in
      (* Fourier-integration tolerance scaled by notional. *)
      if Float.(d > (0.005 *. m.spot) +. 0.02)
      then
        Error
          (sprintf "Heston parity diff=%.4f (C-P=%.4f, S-Ke^-rT=%.4f) spot=%.1f K=%.1f tte=%.3f"
             d lhs rhs m.spot m.strike m.tte)
      else Ok ()
    | _ -> Ok ())

let test_heston_call_bounds () =
  for_all ~n:80 ~f:(fun () ->
    let m = random_market () and hp = random_heston () in
    match heston_price hp m I.Call with
    | Some c ->
      let lower = Float.max 0.0 (parity_rhs m) in
      if Float.(c < lower -. 0.02)
      then Error (sprintf "Heston call %.4f below no-arb lower bound %.4f" c lower)
      else if Float.(c > m.spot +. 0.02)
      then Error (sprintf "Heston call %.4f above spot %.4f" c m.spot)
      else Ok ()
    | None -> Ok ())

(* ── Bates degeneracy: λ=0 ⇒ Heston ──────────────────────── *)

let test_bates_zero_jump_equals_heston () =
  for_all ~n:60 ~f:(fun () ->
    let m = random_market () and hp = random_heston () in
    let bp : Bates.params =
      { heston = hp; jump = { intensity = 0.0; mean = 0.0; vol_jump = 0.0 } }
    in
    let ot = pick_type () in
    match
      heston_price hp m ot,
      Bates.price bp ~spot:m.spot ~strike:m.strike ~tte:m.tte ~rate:m.rate ~option_type:ot
    with
    | Some h, Some b ->
      let d = Float.abs (h -. b) in
      (* phi_jump collapses to 1 at λ=0 ⇒ identical integrand ⇒ machine-precision equal. *)
      if Float.(d > 1e-6 *. (1.0 +. Float.abs h))
      then Error (sprintf "Bates(λ=0)=%.10f ≠ Heston=%.10f (diff=%.3e)" b h d)
      else Ok ()
    | _ -> Ok ())

(* ── Rough Heston: structural invariants (robust under discretisation) ── *)

let rough_price (rp : Rough_heston.params) (m : market) ot =
  Rough_heston.price rp ~spot:m.spot ~strike:m.strike ~tte:m.tte ~rate:m.rate
    ~option_type:ot ~n_steps:300 ()

let random_rough () : Rough_heston.params =
  { v0 = rand 0.02 0.18
  ; kappa = rand 0.5 3.0
  ; theta = rand 0.02 0.18
  ; sigma = rand 0.10 0.50
  ; rho = rand (-0.80) 0.0
  ; h = rand 0.05 0.45
  }

(* NB: parity holds by construction here too (put = call - parity_rhs); this is a
   put-derivation/finiteness guard, not a model-pricing check. *)
let test_rough_heston_parity () =
  for_all ~n:40 ~f:(fun () ->
    let m = random_market () and rp = random_rough () in
    match rough_price rp m I.Call, rough_price rp m I.Put with
    | Some c, Some p ->
      let d = Float.abs ((c -. p) -. parity_rhs m) in
      if Float.(d > (0.01 *. m.spot) +. 0.05)
      then Error (sprintf "Rough-Heston parity diff=%.4f spot=%.1f K=%.1f" d m.spot m.strike)
      else Ok ()
    | _ -> Ok ())

(* Rough-Heston → classical Heston as Hurst h → 0.5 (alpha = h + 0.5 → 1, so the
   fractional Riccati reduces to the standard Heston Riccati). Convergence is at
   the Adams-discretization tolerance (n_steps). This closes the overclaim in
   handlers.ml's handle_rough_heston doc, which says "the parity test checks"
   this limit — previously untested. *)
let test_rough_heston_to_heston () =
  for_all ~n:20 ~f:(fun () ->
    let m = random_market () and hp = random_heston () in
    let rp : Rough_heston.params =
      { v0 = hp.v0; kappa = hp.kappa; theta = hp.theta; sigma = hp.sigma; rho = hp.rho; h = 0.49 }
    in
    let ot = pick_type () in
    match
      heston_price hp m ot,
      Rough_heston.price rp ~spot:m.spot ~strike:m.strike ~tte:m.tte ~rate:m.rate
        ~option_type:ot ~n_steps:400 ()
    with
    | Some h, Some r when Float.(Float.abs h > 1.0) ->
      let rel = Float.abs (h -. r) /. Float.abs h in
      (* h=0.49 (alpha=0.99) at n_steps=400 converges to classical Heston within
         ~1.7% relative across the sampled grid (measured); 3% tolerance catches
         a regression in the fractional Riccati / Adams solver without flaking. *)
      if Float.(rel > 0.03)
      then
        Error
          (sprintf "rough(h=0.49)=%.4f vs heston=%.4f rel=%.3f spot=%.1f K=%.1f tte=%.3f" r h rel
             m.spot m.strike m.tte)
      else Ok ()
    | _ -> Ok ())

(* ── American (BAW) ──────────────────────────────────────── *)

let test_american_ge_european () =
  for_all ~n:120 ~f:(fun () ->
    let m = random_market () in
    let p : American.params =
      { spot = m.spot; strike = m.strike; tte = m.tte; vol = rand 0.05 1.0; rate = m.rate }
    in
    match American.price_call p with
    | Ok r ->
      if Float.(r.american_price < r.european_price -. 1e-6)
      then
        Error (sprintf "american %.4f < european %.4f" r.american_price r.european_price)
      else if Float.(r.early_exercise_premium < -1e-6)
      then Error (sprintf "negative early-exercise premium %.6f" r.early_exercise_premium)
      else if Float.(r.american_price < Float.max 0.0 (m.spot -. m.strike) -. 1e-6)
      then
        Error
          (sprintf "american %.4f below intrinsic %.4f" r.american_price
             (Float.max 0.0 (m.spot -. m.strike)))
      else Ok ()
    | Error _ -> Ok ())

(* ── SABR ────────────────────────────────────────────────── *)

let test_sabr_sane () =
  for_all ~n:80 ~f:(fun () ->
    let m = random_market () and sp = random_sabr () in
    let fwd = m.spot *. Float.exp (m.rate *. m.tte) in
    match Sabr.implied_vol sp ~f:fwd ~k:m.strike ~tte:m.tte with
    | Some iv ->
      if not (Float.is_finite iv) || Float.(iv <= 0.0)
      then Error (sprintf "SABR iv non-positive/non-finite: %.6f" iv)
      else (
        match Sabr.price sp ~spot:m.spot ~strike:m.strike ~tte:m.tte ~rate:m.rate ~option_type:I.Call with
        | Some c ->
          if Float.(c < -0.02) || Float.(c > m.spot +. 0.02)
          then Error (sprintf "SABR call %.4f outside [0, spot=%.1f]" c m.spot)
          else Ok ()
        | None -> Ok ())
    | None -> Ok ())

(* ── Black-Scholes gaps: gamma ≥ 0 and IV round-trip ─────── *)

let bs_random ot : BS.params =
  let spot = rand 10.0 400.0 in
  { spot
  ; strike = spot *. rand 0.7 1.3
  ; tte = rand 0.02 2.0
  ; vol = rand 0.05 1.2
  ; rate = rand 0.0 0.08
  ; option_type = ot
  }

let test_bs_gamma_non_negative () =
  for_all ~n:100 ~f:(fun () ->
    match BS.price_and_greeks (bs_random (pick_type ())) with
    | Ok r ->
      if Float.(r.greeks.gamma < -1e-9)
      then Error (sprintf "BS gamma negative: %.6e" r.greeks.gamma)
      else Ok ()
    | Error _ -> Ok ())

let test_bs_iv_roundtrip () =
  for_all ~n:100 ~f:(fun () ->
    let p = bs_random I.Call in
    match BS.price_and_greeks p with
    | Ok r when Float.(r.price > 0.01) ->
      (match
         BS.implied_vol ~spot:p.spot ~strike:p.strike ~tte:p.tte ~rate:p.rate
           ~option_type:I.Call ~market_price:r.price ()
       with
       | Some iv ->
         (* Round-trip is sloppy for near-zero-vega (deep OTM / near-expiry)
            options; only assert where the option carries meaningful vega. *)
         if Float.(r.greeks.vega > 0.5) && Float.(Float.abs (iv -. p.vol) > 0.01)
         then Error (sprintf "IV round-trip: recovered %.4f vs input %.4f (vega=%.2f)" iv p.vol r.greeks.vega)
         else Ok ()
       | None -> Ok ())
    | _ -> Ok ())

(* ── Runner ──────────────────────────────────────────────── *)

let () =
  Alcotest.run "Pricing model invariants"
    [ ( "heston"
      , [ Alcotest.test_case "put_call_parity" `Quick test_heston_parity
        ; Alcotest.test_case "no_arb_call_bounds" `Quick test_heston_call_bounds
        ] )
    ; ( "bates"
      , [ Alcotest.test_case "zero_jump_equals_heston" `Quick test_bates_zero_jump_equals_heston ] )
    ; ( "rough_heston"
      , [ Alcotest.test_case "put_call_parity" `Quick test_rough_heston_parity
        ; Alcotest.test_case "converges_to_heston_at_h_to_half" `Quick test_rough_heston_to_heston
        ] )
    ; ( "american"
      , [ Alcotest.test_case "american_ge_european_ge_intrinsic" `Quick test_american_ge_european ] )
    ; ( "sabr"
      , [ Alcotest.test_case "iv_positive_price_bounded" `Quick test_sabr_sane ] )
    ; ( "black_scholes"
      , [ Alcotest.test_case "gamma_non_negative" `Quick test_bs_gamma_non_negative
        ; Alcotest.test_case "iv_roundtrip" `Quick test_bs_iv_roundtrip
        ] )
    ]
