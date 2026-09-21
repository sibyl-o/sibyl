(** Tests for Black-Scholes pricing — verify against known analytical values. *)

open Sibyl_contract.Instrument
open Sibyl_pricing

(* ── Helpers ─────────────────────────────────── *)

let check_float msg ~tol expected actual =
  if not (Float.is_finite actual) || Float.compare (Float.abs (expected -. actual)) tol > 0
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

(* Independent mathematical regressions from the 2026-09-15 audit. *)
let unwrap = function Ok x -> x | Error _ -> Alcotest.fail "unexpected pricing error"
let some = function Some x -> x | None -> Alcotest.fail "unexpected None"
let audit_bs = Black_scholes.{spot=100.; strike=100.; tte=1.; vol=0.2; rate=0.05; option_type=Call}

let test_color_elapsed_time () =
  let p = audit_bs in
  let gamma t = (unwrap (Black_scholes.greeks {p with tte=t})).gamma in
  let expected = (gamma (p.tte -. 1e-5) -. gamma (p.tte +. 1e-5)) /. 2e-5 /. 365.25 in
  check_float "elapsed-time color" ~tol:1e-12 expected (Black_scholes.second_order_greeks p).color

let test_heston_short_expiry () =
  let h=Heston.{v0=0.04;kappa=2.;theta=0.04;sigma=0.001;rho=0.} in
  List.iter (fun t ->
    let expected=unwrap(Black_scholes.price {audit_bs with tte=t;rate=0.}) in
    let actual=some(Heston.price h ~spot:100. ~strike:100. ~tte:t ~rate:0. ~option_type:Call) in
    check_float "Heston constant-variance short expiry" ~tol:1e-5 expected actual)
    [0.01;0.001;0.00001]

let test_rough_constant_variance () =
  List.iter(fun hurst ->
    let p=Rough_heston.{v0=0.04;kappa=2.;theta=0.04;sigma=0.;rho=0.;h=hurst} in
    let t=0.01 in
    let z=Rough_heston.char_fn p ~r:0. ~tau:t ~n_steps:200 Complex.{re=1.;im=0.} in
    let expected=Complex.exp Complex.{re= -.0.02*.t;im= -.0.02*.t} in
    check_float "rough deterministic CF real" ~tol:1e-12 expected.re z.re;
    check_float "rough deterministic CF imag" ~tol:1e-12 expected.im z.im)
    [0.1;0.3;0.5]

let test_rough_high_frequency () =
  let p=Rough_heston.{v0=0.04;kappa=2.;theta=0.04;sigma=0.3;rho= -.0.7;h=0.1} in
  let phi=Rough_heston.char_fn p ~r:0.05 ~tau:1. Complex.{re=111.;im=0.} in
  Alcotest.(check bool) "CF is finite and bounded by one" true (Float.is_finite (Complex.norm phi) && Complex.norm phi <= 1.)

let test_rough_zero_initial_variance () =
  let p=Rough_heston.{v0=0.;kappa=2.;theta=0.04;sigma=0.3;rho= -.0.7;h=0.1} in
  let price=some(Rough_heston.price p ~spot:100. ~strike:100. ~tte:0.25 ~rate:0.05 ~option_type:Call ()) in
  Alcotest.(check bool) "variance builds from zero" true (price > 100.-.100.*.exp(-.0.05*.0.25))

let test_rough_martingale_root () =
  let p=Rough_heston.{v0=0.04;kappa=0.1;theta=0.04;sigma=10.;rho=0.9;h=0.1} in
  let z=Rough_heston.char_fn p ~r:0.05 ~tau:1. ~n_steps:2 Complex.{re=0.;im= -1.} in
  check_float "martingale moment" ~tol:1e-12 (exp 0.05) z.re;
  check_float "martingale moment imag" ~tol:1e-12 0. z.im

(* Independent Mittag-Leffler deterministic-variance solution, evaluated
   with a 140-term double-precision series: integral V=.03239652817162533. Unlike theta=v0,
   this checks the fractional solver rather than cancelling its contribution. *)
let test_rough_fractional_convergence () =
  let p=Rough_heston.{v0=0.09;kappa=2.;theta=0.04;sigma=0.;rho=0.;h=0.1} in
  let reference=Complex.{re=0.9838941096512591;im=0.00866019975865742} in
  let error n = Complex.norm (Complex.sub
    (Rough_heston.char_fn p ~r:0.05 ~tau:0.5 ~n_steps:n Complex.{re=1.;im=0.}) reference) in
  let coarse=error 200 and fine=error 800 in
  Alcotest.(check bool) "refinement approaches independent fractional solution" true
    (Float.is_finite fine && fine < coarse /. 2. && fine < 5e-6)

(* Independent SciPy adaptive [0,infinity] integration of the Heston/Bates
   characteristic function, epsabs=epsrel=1e-12. Separate from exact shared
   regression pins. Generator and formulas are recorded in the audit. *)
let test_fourier_independent_oracles () =
  let h=Heston.{v0=0.04;kappa=1.5;theta=0.04;sigma=0.3;rho= -.0.6} in
  let check k ty expected = check_float "independent Heston integral" ~tol:1e-6 expected
    (some(Heston.price h ~spot:100. ~strike:k ~tte:(90./.365.) ~rate:0.05 ~option_type:ty)) in
  check 100. Call 4.5432397905381;
  check 110. Call 0.88122791350899;
  check 90. Put 0.7333477907663;
  let b=Bates.{heston=h;jump={intensity=0.5;mean= -.0.1;vol_jump=0.15}} in
  check_float "independent Bates integral" ~tol:1e-6 5.0706861390488
    (some(Bates.price b ~spot:100. ~strike:100. ~tte:(90./.365.) ~rate:0.05 ~option_type:Call));
  let h=Heston.{v0=0.04;kappa=2.;theta=0.04;sigma=0.35;rho= -.0.7} in
  check_float "independent short Heston" ~tol:1e-6 2.4824956434674
    (some(Heston.price h ~spot:100. ~strike:100. ~tte:(30./.365.) ~rate:0.05 ~option_type:Call))

(* The independent fractional Adams PECE oracle used to live here as three
   hand-copied references checked at a flat 0.002 — looser than the largest
   measured bias (1.3e-3), and covering only three of the five pinned vectors.
   It now lives beside the pins it anchors, in
   tests/shared_test_vectors/rough_heston_reference.json, where all five vectors
   carry an `independent.adams_2000` value and a two-sided measured bias band,
   asserted by test_rough_heston_vectors.ml. One copy of the numbers, five
   vectors covered, and a band that fails if the oracle stops being independent.
   Generator: ocaml/test/reference_rough_prices.py. *)

(* Two halves of one property, because only together do they discriminate.

   The sweep says every price the real model returns sits inside the
   no-arbitrage envelope — true, and it would stay true if the check inside
   fourier_price were deleted, because the model is accurate. A passing sweep
   proves the model, not the guard.

   The rejection half is what tests the GUARD. fourier_price takes char_fn as an
   argument, so an unpriceable transform can be handed to it directly rather
   than inferred: a CF that is identically zero leaves the Black-Scholes control
   variate subtracted with nothing added back, and the result lands outside the
   envelope while staying finite and positive — exactly the shape the previous
   acceptance condition, `price >= 0.0`, waved through. *)
let test_fourier_no_arbitrage_envelope () =
  List.iter
    (fun (v0, kappa, theta, sigma, rho, strike, tte, ty) ->
      let h = Heston.{v0;kappa;theta;sigma;rho} in
      match Heston.price h ~spot:100. ~strike ~tte ~rate:0.05 ~option_type:ty with
      | None -> Alcotest.failf "envelope sweep: priced None at strike %.0f tte %.3f" strike tte
      | Some p ->
        let k_pv = strike *. exp (-0.05 *. tte) in
        let lower, upper =
          match ty with
          | Call -> Float.max (100. -. k_pv) 0., 100.
          | Put -> Float.max (k_pv -. 100.) 0., k_pv
        in
        Alcotest.(check bool)
          (Printf.sprintf "strike %.0f tte %.3f inside [%.6f, %.6f]" strike tte lower upper)
          true
          (Float.compare p (lower -. 1e-9) >= 0 && Float.compare p (upper +. 1e-9) <= 0))
    [ (0.04, 1.5, 0.04, 0.3, -0.6, 50., 1.0, Call)
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 200., 1.0, Call)
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 50., 1.0, Put)
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 200., 1.0, Put)
    ; (0.09, 1.0, 0.09, 0.4, -0.5, 100., 2.0, Call)
    ; (0.04, 2.0, 0.04, 0.35, -0.7, 100., 30. /. 365., Call)
    ; (0.01, 3.0, 0.01, 0.1, 0.0, 130., 0.25, Put) ];
  let unpriceable _ = Complex.{ re = 0.0; im = 0.0 } in
  List.iter
    (fun (strike, ty, label) ->
      match
        Heston.fourier_price ~char_fn:unpriceable ~variance:0.04 ~spot:100. ~strike ~tte:1.0
          ~rate:0.05 ~option_type:ty
      with
      | None -> ()
      | Some p -> Alcotest.failf "%s: returned %.10f, outside the no-arbitrage envelope" label p)
    [ (50., Call, "deep ITM call from a null transform")
    ; (200., Put, "deep ITM put from a null transform") ]

(* Gauss-Laguerre quadrature with n nodes integrates x^m against e^{-x} on
   [0,inf) EXACTLY for m <= 2n-1, and the exact value is m!. That identity is
   what makes the node/weight table correct or not, so it — not a transcription
   of someone else's table — is what this checks: a wrong weight cannot satisfy
   it, and satisfying it does not depend on where the table came from.

   Measured against the weights this file replaced, whose low-order moments were
   truncated: m=0 (which is just the weights summing to 1) was off by 2.1e-9
   against the present 1.1e-16, and by m=17 the old table was off by more than
   1%, reaching 99.9% at m=63. The bands below are the measured envelope of the
   present table plus room: they fail on the old table at BOTH ends.

   The sweep stops at m=24 because of float64, not because of the rule: x^m for
   the largest node (111.75) and m=40 loses enough precision that the identity
   itself is only representable to ~9e-5. *)
let test_gauss_laguerre_moments () =
  let nodes = Heston.gl_nodes and weights = Heston.gl_weights in
  Alcotest.(check int) "one weight per node" (Array.length nodes) (Array.length weights);
  let factorial = ref 1.0 in
  for m = 0 to 24 do
    if m > 0 then factorial := !factorial *. float_of_int m;
    let quadrature = ref 0.0 in
    Array.iteri (fun i x -> quadrature := !quadrature +. weights.(i) *. (x ** float_of_int m)) nodes;
    let rel = abs_float (!quadrature -. !factorial) /. !factorial in
    (* m=0 is the normalisation, exactly representable; the rest degrade with
       the dynamic range of x^m. Both bounds are measured, not chosen. *)
    let tol = if m = 0 then 1e-13 else 1e-5 in
    if rel > tol then
      Alcotest.failf
        "Gauss-Laguerre moment m=%d: quadrature %.17g vs exact %d! = %.17g, \
         relative error %.3e exceeds %.1e — the node/weight table is wrong"
        m !quadrature m !factorial rel tol
  done

let test_american_nondividend () =
  let p=American.{spot=100.;strike=100.;tte=1.;vol=2.;rate=0.05} in
  let r=unwrap(American.price_call p) in
  check_float "non-dividend American equals European" ~tol:1e-10 r.european_price r.american_price;
  Alcotest.(check bool) "no finite exercise boundary" true (r.critical_price=infinity)

(* A structurally different lattice: Jarrow-Rudd puts the drift in the up/down
   factors and fixes p=1/2, where CRR fixes ud=1 and solves for p. Both converge
   to the same American value, so JR is an oracle for the CRR branch that does
   not share its arithmetic. Written here rather than generated because it is
   fifteen lines and the point is that it is NOT the code under test. *)
let jarrow_rudd_call ~s ~k ~tte ~vol ~rate ~steps =
  let dt = tte /. float_of_int steps in
  let nu = (rate -. 0.5 *. vol *. vol) *. dt and sd = vol *. sqrt dt in
  let u = exp (nu +. sd) and d = exp (nu -. sd) in
  let discount = exp (-.rate *. dt) in
  let values =
    Array.init (steps + 1) (fun j ->
      Float.max (s *. (u ** float_of_int j) *. (d ** float_of_int (steps - j)) -. k) 0.)
  in
  for i = steps - 1 downto 0 do
    for j = 0 to i do
      let exercise =
        Float.max (s *. (u ** float_of_int j) *. (d ** float_of_int (i - j)) -. k) 0.
      in
      values.(j) <- Float.max exercise (discount *. 0.5 *. (values.(j + 1) +. values.(j)))
    done
  done;
  values.(0)

(* The case this file used to check — spot 200, strike 100 — cannot see the tree
   at all. There `american_price = max european (max (s-k) tree)` is pinned at
   the intrinsic floor of 100, above the European 94.878, so the assertion holds
   whatever the tree returns. Measured 2026-09-21: with `crr_call` multiplied by
   zero, `dune test` still exits 0 with no failures across the whole OCaml suite.
   That case is kept below, relabelled as the floor check it actually is, and the
   tree's own value is now checked where it is the binding number. *)
let test_american_negative_rate () =
  let deep = American.{spot=200.;strike=100.;tte=1.;vol=0.2;rate= -.0.05} in
  let r=unwrap(American.price_call deep) in
  check_float "deep ITM is pinned at the intrinsic floor, not by the tree" ~tol:1e-8
    100. r.american_price;
  check_float "premium consistent" ~tol:1e-12 (r.american_price-.r.european_price) r.early_exercise_premium;

  (* At the money with a negative rate, deferring payment of the strike COSTS
     money, so early exercise carries real value: intrinsic is 0 and European is
     5.8593, so the returned number can only have come from the tree. *)
  let atm = American.{spot=100.;strike=100.;tte=1.;vol=0.2;rate= -.0.05} in
  let r=unwrap(American.price_call atm) in
  check_float "European baseline unchanged by the tree" ~tol:1e-9 5.859286811585 r.european_price;
  Alcotest.(check bool) "the tree's value is what is returned, not a floor" true
    (r.american_price > r.european_price +. 0.1 && r.american_price > Float.max (100. -. 100.) 0.);
  (* The library's convergence rule stops at 2048 steps here; JR at 2048 is the
     independent number. They agree to 2.0e-4 — a lattice-discretization gap, not
     a tolerance chosen to fit. A tree returning zero, or a wrong risk-neutral
     probability, misses this by whole currency units. *)
  let reference = jarrow_rudd_call ~s:100. ~k:100. ~tte:1. ~vol:0.2 ~rate:(-0.05) ~steps:2048 in
  check_float "CRR agrees with an independent Jarrow-Rudd lattice" ~tol:2.0e-4
    reference r.american_price;
  check_float "premium consistent" ~tol:1e-12 (r.american_price-.r.european_price) r.early_exercise_premium;

  (* critical_price carries two different meanings in the same float. At r >= 0
     infinity is a FACT (early exercise is never optimal); in the CRR branch it
     means NOT COMPUTED, and a finite boundary does exist. Pinned here so the
     overload is visible rather than inferred; handlers.ml maps both to JSON
     null, which conflates them further. Follow-up: make it a variant. *)
  Alcotest.(check bool) "r<0 has a real premium but reports no boundary" true
    (r.early_exercise_premium > 0. && r.critical_price = infinity)

(* Fail closed rather than return a price that admits arbitrage: with vol so low
   that e^{r dt} falls outside [d, u] at every step count, the tree has no
   risk-neutral probability and price_call must say so instead of guessing. *)
let test_american_tree_refuses_when_unpriceable () =
  let p = American.{spot=100.;strike=100.;tte=1.;vol=0.001;rate= -.0.5} in
  match American.price_call p with
  | Error American.Tree_not_converged -> ()
  | Error e -> Alcotest.failf "expected Tree_not_converged, got %s"
                 (Core.Sexp.to_string (American.sexp_of_error e))
  | Ok r -> Alcotest.failf "expected a refusal, got american_price %.10f" r.american_price

let test_merton_identity_jumps () =
  let p=Merton_jump.{spot=100.;strike=100.;tte=1.;vol=0.01;rate=0.;jump_intensity=1.;jump_mean=0.;jump_vol=0.;option_type=Call;n_terms=100} in
  check_float "zero-size jumps leave BS unchanged" ~tol:1e-10
    (unwrap(Black_scholes.price {audit_bs with vol=0.01;rate=0.})) (unwrap(Merton_jump.price p))

let test_exotic_cashflow_discount () =
  let open Sibyl_contract.Combinator in
  let config=Exotic.{n_paths=1;n_steps=100;seed=Some 1;use_antithetic=false;use_control_variate=false} in
  let c=And_(When(At 0.5,One USD),When(At 1.,One USD)) in
  let actual=Exotic.price_monte_carlo ~tte:1. c ~spot:100. ~model:(GBM{vol=0.;rate=0.1}) ~config in
  check_float "cashflows discounted at payment time" ~tol:1e-12 (exp(-.0.05)+.exp(-.0.1)) actual

(* ── Test runner ─────────────────────────────── *)

let () =
  Alcotest.run
    "pricing"
    [ ( "audit_regressions"
      , [ Alcotest.test_case "color_elapsed" `Quick test_color_elapsed_time
        ; Alcotest.test_case "heston_short" `Quick test_heston_short_expiry
        ; Alcotest.test_case "rough_deterministic" `Quick test_rough_constant_variance
        ; Alcotest.test_case "rough_high_frequency" `Quick test_rough_high_frequency
        ; Alcotest.test_case "rough_zero_v0" `Quick test_rough_zero_initial_variance
        ; Alcotest.test_case "rough_martingale_root" `Quick test_rough_martingale_root
        ; Alcotest.test_case "rough_fractional_convergence" `Quick test_rough_fractional_convergence
        ; Alcotest.test_case "fourier_oracles" `Quick test_fourier_independent_oracles
        ; Alcotest.test_case "fourier_arb_envelope" `Quick test_fourier_no_arbitrage_envelope
        ; Alcotest.test_case "gauss_laguerre_moments" `Quick test_gauss_laguerre_moments
        ; Alcotest.test_case "american_nondividend" `Quick test_american_nondividend
        ; Alcotest.test_case "american_negative" `Quick test_american_negative_rate
        ; Alcotest.test_case "american_tree_refuses" `Quick test_american_tree_refuses_when_unpriceable
        ; Alcotest.test_case "merton_identity" `Quick test_merton_identity_jumps
        ; Alcotest.test_case "cashflow_discount" `Quick test_exotic_cashflow_discount ] )
    ; ( "norm_cdf"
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
