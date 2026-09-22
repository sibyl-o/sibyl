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

(* Two halves of one property, because only together do they discriminate, and
   because each half can only kill mutations in one direction.

   An ACCEPT case fails when a bound is moved INWARD — it catches tightening.
   A REJECT case fails when a bound is moved OUTWARD — it catches loosening.
   The first version of this test had seven accept cases that all sat far from
   every bound, and two reject cases that both tripped an UPPER bound. Between
   them they pinned that the bounds exist. They pinned nothing about where the
   bounds are: a round-2 panel produced six different surviving edits, among
   them `Call lower -> 0.0`, `Call upper -> 100.0` (every case used spot 100),
   `Call upper -> spot *. exp (-.rate *. tte)`, and `Call upper -> spot *.
   1.0001`. Every one of them passed.

   So each case below is annotated with the edit it kills, and the two halves
   are built to bracket each bound from both sides. Measured 2026-09-21: all
   seven of those bound edits now fail this test.

   THREE EDITS STILL SURVIVE IT, and they are named here rather than left for
   the next reviewer to find. Setting the library's slack to 0.0, widening it
   to 1e-6, and deleting the `price >= 0.0` conjunct all leave the suite green.
   All three live inside a window of width ~1e-7 around a bound, and a test
   that placed a price in that window would be measuring the difference
   between two libm implementations rather than this guard. The bounds'
   POSITIONS are pinned; the slack's magnitude is not, and cannot portably be. *)
let test_fourier_no_arbitrage_envelope () =
  (* THE SLACK'S VALUE, pinned against literals — the half that sharing one
     definition cannot supply. Referencing `Heston.arb_slack` below makes the
     test track the guard, but it also makes every envelope assertion MONOTONE
     in the slack, because widening it loosens the library and the test in the
     same step. So `1e-9 -> 1e-8` survived every check here, as did deleting the
     `Float.max 1.0` floor. Sharing prevents DRIFT; only a pin prevents silent
     LOOSENING, and the two are different failure modes.
     The expectations are written as literals on purpose. Writing them as
     `1e-9 *. Float.max 1.0 bound` would recreate the second copy — a pin has to
     be an assertion ON the constant, not a recomputation OF it.
     0.5 and 0.0 exercise the floor, whose only live domain is bounds in
     (0, 1) and which the docstring previously admitted was unexercised.

     Compared to a RELATIVE 1e-9, not bit-exactly, but only ONE row needs the
     window: multiplying by 1.0 and by 2.0 is exact in IEEE-754, so the first
     four rows compare bit-identically and their residual is exactly zero. 100
     is not a power of two, `1e-9 *. 100.0` is not the same double as the
     literal `1e-7` (they print identically and differ in the last bits), and an
     exact compare here failed on correct code — measured. A part-per-billion
     window is still ~10 orders tighter than any real recalibration, which moves
     the constant by 2x or more.

     One wrong body survives all five rows: `1e-9 *. Float.max 1.0 (Float.abs
     bound)`, which differs only for bound < -1. No row pins it because no
     caller can reach it — `fourier_price` returns None unless `spot > 0.0` and
     `strike > 0.0`, so `lower` is a `Float.max _ 0.0` and `upper` is a spot or
     a discounted strike. A row at -1.0 would pin a domain the guard at the top
     of `fourier_price` already excludes. Named here rather than asserted,
     because that is what an equivalent-on-domain mutant is owed. *)
  List.iter
    (fun (bound, expected) ->
      let got = Heston.arb_slack bound in
      if Float.compare (Float.abs (got -. expected)) (1e-9 *. expected) > 0 then
        Alcotest.failf
          "arb_slack %.4f is %.6e, expected %.6e. If you are recalibrating the \
           envelope's tolerance, update these literals in the same commit."
          bound got expected)
    [ (0.0, 1e-9)    (* floor: a zero bound must not collapse the tolerance *)
    ; (0.5, 1e-9)    (* floor: the only domain where Float.max 1.0 is live *)
    ; (1.0, 1e-9)    (* the floor's boundary *)
    ; (2.0, 2e-9)    (* scaling begins above 1.0 *)
    ; (100.0, 1e-7)  (* scaling at the magnitude the envelope actually sees *)
    ];
  let inside label p ~lower ~upper =
    (* The library's OWN slack function, referenced — not a local copy of its
       expression. An earlier revision re-declared `1e-9 *. Float.max 1.0 bound`
       here and a comment claimed that made the test track the guard, but a
       second copy tracks nothing. `Heston.arb_slack` is now exported so there
       is one definition. *)
    let slack_of = Heston.arb_slack in
    if not (Float.compare p (lower -. slack_of lower) >= 0
            && Float.compare p (upper +. slack_of upper) <= 0) then
      Alcotest.failf "%s: priced %.10f, outside [%.10f, %.10f]" label p lower upper
  in
  List.iter
    (fun (v0, kappa, theta, sigma, rho, spot, strike, tte, rate, ty, label) ->
      let h = Heston.{v0;kappa;theta;sigma;rho} in
      match Heston.price h ~spot ~strike ~tte ~rate ~option_type:ty with
      | None -> Alcotest.failf "%s: legitimate parameters priced None" label
      | Some p ->
        let discounted_strike = strike *. exp (-.rate *. tte) in
        let lower, upper =
          match ty with
          | Call -> Float.max (spot -. discounted_strike) 0., spot
          | Put -> Float.max (discounted_strike -. spot) 0., discounted_strike
        in
        inside label p ~lower ~upper)
    [ (0.04, 1.5, 0.04, 0.3, -0.6, 100., 50., 1.0, 0.05, Call, "ITM call")
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 100., 200., 1.0, 0.05, Call, "OTM call")
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 100., 50., 1.0, 0.05, Put, "OTM put")
    ; (0.09, 1.0, 0.09, 0.4, -0.5, 100., 100., 2.0, 0.05, Call, "two-year ATM call")
    ; (0.04, 2.0, 0.04, 0.35, -0.7, 100., 100., 30. /. 365., 0.05, Call, "30-day ATM call")
    ; (0.01, 3.0, 0.01, 0.1, 0.0, 100., 130., 0.25, 0.05, Put, "low-vol OTM put")
      (* Price 84.4340 against spot*e^{-rT} = 77.8801. A call can be worth up
         to S when the strike goes to zero, so "discount the upper bound the
         way the put arm does" is wrong, and this is the only case that says
         so. It also sits 1.0e-2 above its own lower bound — the tightest
         legitimate call here, which is what bounds the false-rejection risk. *)
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 100., 20., 5.0, 0.05, Call, "deep ITM call, upper bound is S not S*e^{-rT}")
      (* Price 90.24616 against a lower bound of 90.245885: 2.8e-4 of room,
         the tightest legitimate case in the file. Forgetting to discount the
         put's lower bound gives max(K-S,0) = 100, which rejects this. *)
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 100., 200., 1.0, 0.05, Put, "deep ITM put, lower bound is Ke^{-rT}-S not K-S")
      (* Nothing else leaves spot = 100, so every bound could be hardcoded to
         it and the suite would not notice. Price 9829.93 on a 95000 spot. *)
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 95000., 95000., 1.0, 0.05, Call, "crypto scale, spot is not 100")
      (* Likewise rate: every other case is 0.05. *)
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 100., 100., 1.0, 0.20, Call, "rate is not 0.05")
      (* Round 3 pinned the CALL ceiling and left its mirror image unpinned:
         every put above priced below spot, so `Put upper -> spot` survived the
         whole suite. A deep ITM put's ceiling is K*e^{-rT}, which sits ABOVE
         spot — price 137.807 against a spot of 100 and a ceiling of 237.807.
         Six panel legs named this; it is the same hole as the call's, missed
         because the call's fix was built to order rather than by asking the
         symmetric question. *)
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 100., 250., 1.0, 0.05, Put, "deep ITM put priced ABOVE spot")
      (* The deep ITM call above prices 84.434 against a spot of 100, so it does
         not pin the ceiling tightly: `Call upper -> spot *. 0.9` still accepts
         it. This one prices 95.285, above 0.9*spot. *)
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 100., 5., 1.0, 0.05, Call, "ITM call priced above 0.9*spot")
      (* The tightest call the real model gives, and it was sitting in the
         measurement table below this test as PROSE while `Call upper ->
         spot *. 0.96` stayed alive. Price 99.070 on a spot of 100 — 0.9907 of
         the ceiling — so any ceiling shaved below 0.99*spot now refuses a
         legitimate price. Five panel legs named the 0.96 mutation; one pointed
         out the answer was already written down here. *)
    ; (0.04, 1.5, 0.04, 0.3, -0.6, 100., 1., 1.0, 0.05, Call, "ITM call priced at 0.99*spot") ];

  (* Bates reaches fourier_price through the same entry point with a jump CF,
     so the guard is on its path too and nothing was exercising it there. *)
  let b = Bates.{heston = Heston.{v0=0.04;kappa=1.5;theta=0.04;sigma=0.3;rho= -.0.6}
                ; jump = {intensity=0.5; mean= -.0.1; vol_jump=0.15}} in
  List.iter
    (fun (strike, tte, ty, label) ->
      match Bates.price b ~spot:100. ~strike ~tte ~rate:0.05 ~option_type:ty with
      | None -> Alcotest.failf "%s: legitimate Bates parameters priced None" label
      | Some p ->
        let discounted_strike = strike *. exp (-0.05 *. tte) in
        let lower, upper =
          match ty with
          | Call -> Float.max (100. -. discounted_strike) 0., 100.
          | Put -> Float.max (discounted_strike -. 100.) 0., discounted_strike
        in
        inside label p ~lower ~upper)
    [ (100., 1.0, Call, "Bates ATM call")
    ; (50., 1.0, Call, "Bates deep ITM call")
    ; (200., 1.0, Put, "Bates deep ITM put") ];

  (* The rejection half. fourier_price takes char_fn as an argument, so an
     unpriceable transform goes in directly instead of being inferred.

     Scaling the Black-Scholes transform by a constant moves the price along a
     straight line through the BS value, because the control variate makes the
     integral proportional to (scale - 1). That gives a dial: scale 1 is the BS
     price, scale 0 overshoots above the upper bound, and scale > 1 walks the
     price down through the lower bound. Every value below stays finite and
     POSITIVE, so the previous acceptance condition `price >= 0.0` returned all
     of them as prices. *)
  let scaled_bs scale ~variance ~rate ~tte u =
    let iu = Complex.mul Complex.i u in
    let bs =
      Complex.exp
        (Complex.sub
           (Complex.mul Complex.{re = rate *. tte; im = 0.} iu)
           (Complex.mul Complex.{re = 0.5 *. variance; im = 0.} (Complex.add (Complex.mul u u) iu)))
    in
    Complex.mul Complex.{re = scale; im = 0.} bs
  in
  List.iter
    (fun (scale, strike, ty, label) ->
      match
        Heston.fourier_price
          ~char_fn:(scaled_bs scale ~variance:0.04 ~rate:0.05 ~tte:1.0)
          ~variance:0.04 ~spot:100. ~strike ~tte:1.0 ~rate:0.05 ~option_type:ty
      with
      | None -> ()
      | Some p -> Alcotest.failf "%s: returned %.10f as a price" label p)
    [ (* Above the upper bound. 0.0 gives 100.003 on a spot of 100 — a call
         worth more than the stock it is written on. That alone kills
         `upper -> spot *. 1.0001`, because a reject case fails the moment the
         bound is loosened past the price, not only when the price clears the
         loosened bound. -1.0 at 147.57 is the same assertion with four orders
         more room, so a much larger loosening cannot hide either. *)
      (0.0, 50., Call, "call at 100.003 on a spot of 100")
    ; (-1.0, 50., Call, "call at 147.57 on a spot of 100")
    ; (0.0, 200., Put, "put above K*e^{-rT}")
      (* Below the lower bound, still positive. 1.5 puts the call at 28.66
         against an intrinsic floor of 52.44, and the put at 40.25 against
         90.25. These are what kill `lower -> 0.0` on each arm. *)
    ; (1.5, 50., Call, "call at 28.66 below its 52.44 intrinsic floor")
    ; (1.5, 200., Put, "put at 40.25 below its 90.25 intrinsic floor")
      (* Between the undiscounted and discounted call floors: 51.22 sits above
         max(S-K,0) = 50 and below max(S-K*e^{-rT},0) = 52.4385. This is the
         only case that separates the two, so it is what kills
         `lower -> Float.max (spot -. strike) 0.0`. *)
    ; (1.0256, 50., Call, "call at 51.22, above S-K but below S-Ke^{-rT}")
      (* A put whose ceiling is BELOW spot. Every other put here is deep ITM,
         where K*e^{-rT} > spot, so `Put upper -> Float.max spot
         discounted_strike` was indistinguishable from the real ceiling on all
         of them and survived the whole suite — named by one leg, confirmed by
         running it. At K=50 the ceiling is 47.561471 while spot is 100, so a
         price of ~57 is above the ceiling and below spot: the real guard
         refuses it (measured: None), the mutation accepts it. *)
    ; (-0.2, 50., Put, "put at ~57, above its 47.56 ceiling but below spot") ];

  (* A call accept close under its ceiling. The tightest real-model call in the
     accept list prices 99.070 — 0.9907 of spot — so `Call upper -> spot *.
     0.995` refused nothing the suite asserts and survived it. Named by one leg,
     confirmed by running it. This prices 99.82032530, or 0.998203 of spot, so
     any ceiling shaved below 0.998*spot now refuses a legitimate price.

     The residual, stated rather than glossed: the ceiling is pinned to the BAND
     (0.998203, 1.0004) * spot — the tightest accept here against the tightest
     reject, which is the deep-OTM call at 1.0004 on a spot of 1. A mutation
     inside that band, `Call upper -> spot *. 0.999`, still survives; measured.
     That is 0.18% of spot rather than the 1% it was, and closing it further
     needs an accept nearer the ceiling than this scheme can aim. *)
  (match
     Heston.fourier_price
       ~char_fn:(scaled_bs 0.0 ~variance:0.04 ~rate:0.05 ~tte:1.0)
       ~variance:0.04 ~spot:100. ~strike:1. ~tte:1.0 ~rate:0.05 ~option_type:Call
   with
   | Some _ -> ()
   | None ->
     Alcotest.fail
       "a call priced 99.82 on a spot of 100 is legitimate — below the ceiling \
        and above the discounted intrinsic — and must not be refused");

  (* WHERE THIS SCHEME STOPS PRODUCING PRICES AT ALL, measured rather than
     assumed. Round 2's panel warned that the envelope could refuse a
     legitimate price when quadrature noise pushes it past a bound, and guessed
     the risk sat around 1e-6. Measured on this table at spot 100, tte 1,
     rate 0.05, walking the strike down:

       K=20  price 80.976 vs floor 80.975   +5.6e-4  accepted
       K=10  price 90.476 vs floor 90.488   -1.2e-2  REFUSED
       K=5   price 95.285 vs floor 95.244   +4.1e-2  accepted
       K=2   price 98.052 vs floor 98.098   -4.6e-2  REFUSED
       K=1   price 99.070 vs floor 99.049   +2.1e-2  accepted

     The error oscillates in sign and reaches 4.6 cents on a 100 underlying —
     four orders worse than the panel's estimate, and not monotonic in
     moneyness, because `exp(-i*x*log(K/S))` oscillates faster than 32
     Gauss-Laguerre nodes resolve once the strike is far from spot.

     So this is a real behaviour change and it is deliberate: at K=2 the engine
     used to return 98.052, which is BELOW the no-arbitrage floor of 98.098 and
     therefore not a price. It now returns None. Fail-closed is right, but a
     caller that priced deep ITM calls before will now see None, and that
     belongs in the record rather than in a surprise. Fixing the accuracy needs
     more nodes or a different contour, not a wider envelope. *)
  (* Pinned as the INVARIANT, not as today's inaccuracy. An earlier version
     asserted None outright, which would have gone red the day someone added
     nodes or moved the contour — punishing the fix this comment asks for.
     Four legs said so. What must hold forever is that this function never
     returns a price below the no-arbitrage floor; whether it returns None or a
     correct number is the scheme's business. *)
  (* The grace is the GUARD'S OWN function, called — not a literal and not a
     copy of its expression. Two corrections, both from review. First: an
     earlier revision wrote `-. 1e-7`, a third number that is neither zero nor
     what the guard uses (9.81e-8 at this bound), forty lines after `inside`'s
     comment argues against an independently written tolerance. Second, and this
     is the one that mattered: the fix for THAT re-declared `slack_of` locally
     and claimed "a change to the guard's slack moves this test with it" — false,
     because a second copy tracks nothing. `Heston.arb_slack`
     is exported, so the claim is now true by construction rather than by
     assertion. *)
  (let floor_at_k2 = 100. -. 2. *. exp (-0.05) in
   match
     Heston.price Heston.{v0=0.04;kappa=1.5;theta=0.04;sigma=0.3;rho= -.0.6}
       ~spot:100. ~strike:2. ~tte:1.0 ~rate:0.05 ~option_type:Call
   with
   | None -> ()                                   (* today: 98.0517 < floor, refused *)
   | Some p when Float.compare p (floor_at_k2 -. Heston.arb_slack floor_at_k2) >= 0 -> ()
   | Some p ->
     Alcotest.failf
       "deep ITM call at strike 2 returned %.8f, below the no-arbitrage floor \
        %.8f. A number under the floor is not a price. This scheme computed \
        98.05172443 when the test was written and correctly refused; if it now \
        returns a number it must be at or above the floor."
       p floor_at_k2);

  (* A deep-OTM call whose ceiling is spot while its strike is enormous. This
     separates PER-BOUND slack from a single shared one, and it exists because
     a shared slack scaled by max(spot, K*e^{-rT}) — an earlier attempt at the
     deep-ITM-put problem — guarded a ceiling of 1.0 with a tolerance of
     9.5e-4. That is 951229x the slack that bound NEEDED (1e-9 * 1.0 = 1e-9),
     not 951229x the bound, which would be nonsense — 9.5e-4 is 9.5e-4 OF a
     bound of 1.0. The wrong phrasing was corrected in heston.ml and survived
     here, in the second copy, which is the usual way a corrected claim comes
     back. Measured under that version: this call prices at 1.00040000 on a
     stock worth 1.00000000 and was ACCEPTED. Per-bound slack rejects it. *)
  (match
     Heston.fourier_price
       ~char_fn:(scaled_bs 1.0037477972 ~variance:0.04 ~rate:0.05 ~tte:1.0)
       ~variance:0.04 ~spot:1. ~strike:1_000_000. ~tte:1.0 ~rate:0.05 ~option_type:Call
   with
   | None -> ()
   | Some p ->
     Alcotest.failf
       "deep OTM call priced %.10f on a spot of 1.0 — a call cannot be worth more \
        than the stock it is written on, and the strike must not set the slack \
        for a bound made of spot"
       p);

  (* THE MIRROR OF THE CASE ABOVE, on the side an earlier comment here called
     unpinnable. Same geometry — spot 1, strike 1e6 — where the put's floor is
     K*e^{-rT} - spot = 951228.4245 and the two candidate slacks are
     1e-9 * 951228.4 = 9.5e-4 (per bound) against 1e-9 * 1.0 = 1e-9 (spot
     only). That is a 9.5e-4 window, the same width as the call window, so it
     is hittable by exactly the technique the call case uses.

     The transform is tuned to land the price 1e-5 BELOW the floor: quadrature
     noise of that size on a bound of 951228 is 1e-11 relative, which the
     scheme must tolerate. Per-bound slack accepts it; spot-only slack refuses
     it. So this test fails if the put's slack ever stops scaling with the
     bound it guards — the mutation the comment previously admitted survived. *)
  (match
     Heston.fourier_price
       ~char_fn:(scaled_bs 0.999999962537 ~variance:0.04 ~rate:0.05 ~tte:1.0)
       ~variance:0.04 ~spot:1. ~strike:1_000_000. ~tte:1.0 ~rate:0.05 ~option_type:Put
   with
   | Some _ -> ()
   | None ->
     Alcotest.fail
       "deep ITM put refused at 1e-5 below a floor of 951228.4245: the slack \
        must scale with K*e^{-rT}, the bound being guarded, not with spot");

  (* And the put ceiling from ABOVE. A reject case fails the moment the bound is
     loosened past the price, so this is what stops the ceiling being raised.

     Two corrections to an earlier version of this comment, both from review.
     It claimed this case killed `Put upper -> spot *. 1.5` and
     `-> discounted_strike *. 0.58`; it does not. A reject case cannot catch a
     TIGHTER bound, and 1.5 and 0.58*237.8 are tighter than the real ceiling
     here — under either mutation this still returns None and still passes.
     What kills both is the ACCEPT case immediately above, whose ~951228 price
     a ceiling of 1.5 would refuse. Three legs pointed this out independently
     and they are right.

     It also asserted this "prices 951230.4245". That is not checkable from
     outside: the case returns None, so the price never escapes the guard. The
     scale was chosen to land above the ceiling and the measurement that it
     does is the None itself. Stating an exact price for a value the test
     cannot observe is the kind of claim this PR keeps having to retract. *)
  (match
     Heston.fourier_price
       ~char_fn:(scaled_bs 1.007492597345 ~variance:0.04 ~rate:0.05 ~tte:1.0)
       ~variance:0.04 ~spot:1. ~strike:1_000_000. ~tte:1.0 ~rate:0.05 ~option_type:Put
   with
   | None -> ()
   | Some p ->
     Alcotest.failf
       "put priced %.6f above its own ceiling K*e^{-rT} = 951229.424501; a put \
        cannot be worth more than the discounted strike it pays"
       p)

(* Gauss-Laguerre quadrature with n nodes integrates x^m against e^{-x} on
   [0,inf) EXACTLY for m <= 2n-1, and the exact value is m!. That identity is
   what makes the node/weight table correct or not, so it — not a transcription
   of someone else's table — is what this checks: a wrong weight cannot satisfy
   it, and satisfying it does not depend on where the table came from.

   Measured against the weights this file replaced, whose low-order moments were
   truncated: m=0 (which is just the weights summing to 1) was off by 2.1e-9
   against the present 1.1e-16, and by m=17 the old table was off by more than
   1%, reaching 99.9% at m=63.

   A CORRECTION TO THIS COMMENT, since the first version of it was wrong.
   It claimed the sweep stops at m=24 because float64 cannot represent the
   identity further out. That is false: recomputing the same sums in 60-digit
   decimal gives byte-identical errors, so the residual is the TABLE's, not the
   arithmetic's. The real cause is that ten of the thirty-two NODES are wrong,
   up to 8.6e-6 relative — this file corrected the weights and left the nodes.
   With a corrected node table the identity holds to 1.29e-14 across all
   sixty-four moments, nine orders tighter than the band below. PR #2303 fixes
   the nodes and replaces this test with one that runs to m=63 at 1e-13.

   Until then the band here is set by the node errors, and "a wrong weight
   cannot satisfy it" is true only above a magnitude threshold: a typo in the
   eighth significant figure of a mid-table weight moves these moments by far
   less than 1e-5 and would slip through. It catches gross corruption, which is
   the kind that moves prices. *)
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
    (r.american_price > r.european_price +. 0.1
     && r.american_price > Float.max (atm.spot -. atm.strike) 0.);
  (* The library's convergence rule stops at 2048 steps here; JR at 2048 is the
     independent number. Measured gap 1.94e-4, so the 2.0e-4 tolerance is the
     measurement plus a little, not a round number chosen to fit.

     An earlier version of this comment said a zeroed tree "misses this by whole
     currency units". That was overstated and the panel was right to say so: a
     zeroed tree returns max(european, 0) = 5.859, which misses JR by the
     early-exercise premium, about 0.40 — caught easily, but not by whole units.
     A wrong risk-neutral probability is the case that misses by units. *)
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

(* The vectors test passes ~n_steps:200 explicitly while the old test it
   replaced used the default. Nothing pinned that those are the same call, so a
   change to the default would silently stop being covered. This is that pin. *)
let test_rough_default_n_steps_is_200 () =
  let p = Rough_heston.{v0=0.04;kappa=1.5;theta=0.04;sigma=0.3;rho= -.0.6;h=0.1} in
  let explicit =
    some (Rough_heston.price p ~spot:100. ~strike:100. ~tte:(90./.365.) ~rate:0.05
            ~option_type:Call ~n_steps:200 ())
  and defaulted =
    some (Rough_heston.price p ~spot:100. ~strike:100. ~tte:(90./.365.) ~rate:0.05
            ~option_type:Call ())
  in
  check_float "the default n_steps is the 200 the shared vectors pin" ~tol:0.0
    explicit defaulted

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
        ; Alcotest.test_case "rough_default_n_steps" `Quick test_rough_default_n_steps_is_200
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
