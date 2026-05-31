(** Barone-Adesi & Whaley (1987) American-call approximation.

    A line-for-line OCaml port of [src/sibyl/domains/crypto/american_pricer.py]
    ([BAWPricer.price_call]). Crypto uses BAW as the early-close model for
    prediction-market contracts (Kalshi/Polymarket settle before expiry, making
    them functionally American). This brings that pricer behind the quant kernel
    so Python can reach it — the unblocker for ADR-010 Blocker 1.

    Validated cross-language at ~1e-9 against the Python [BAWPricer] (both sides
    use the erf-accurate [Math_utils.norm_cdf]); see tests/shared_test_vectors/
    american_reference.json + test_american_vectors.{ml,py}. The Python side is
    the reference of record (crypto v16b's features come from it), so the golden
    is pinned from Python.

    Call-only (the Python [BAWPricer] only implements [price_call]). *)

open! Core

type params =
  { spot : float
  ; strike : float
  ; tte : float    (** years *)
  ; vol : float
  ; rate : float
  }

type result =
  { european_price : float
  ; american_price : float          (** >= european_price *)
  ; early_exercise_premium : float  (** american - european *)
  ; critical_price : float          (** S* — spot above which exercise is optimal *)
  }
[@@deriving sexp]

type error =
  | Non_positive_spot
  | Non_positive_strike
[@@deriving sexp]

let max_iter = 100
let tol = 1e-8

(* European BS call + delta, mirroring the Python BAWPricer helpers EXACTLY —
   including the degenerate-input fallbacks (which differ from Black_scholes'
   Error path) — so the port is bug-for-bug faithful. *)
let bs_call ~s ~k ~tte ~vol ~rate =
  if Float.(tte <= 0.0) || Float.(vol <= 0.0) || Float.(s <= 0.0) || Float.(k <= 0.0)
  then Float.max (s -. k) 0.0
  else (
    let d1, d2, _ = Black_scholes.d1_d2 ~spot:s ~strike:k ~tte ~vol ~rate in
    (s *. Math_utils.norm_cdf d1)
    -. (k *. Float.exp (Float.neg rate *. tte) *. Math_utils.norm_cdf d2))

let bs_delta ~s ~k ~tte ~vol ~rate =
  if Float.(tte <= 0.0) || Float.(vol <= 0.0) || Float.(s <= 0.0) || Float.(k <= 0.0)
  then if Float.(s > k) then 1.0 else 0.0
  else (
    let d1, _, _ = Black_scholes.d1_d2 ~spot:s ~strike:k ~tte ~vol ~rate in
    Math_utils.norm_cdf d1)

let price_call (p : params) : (result, error) Result.t =
  let { spot = s; strike = k; tte = t; vol = sigma; rate = r } = p in
  if Float.(s <= 0.0)
  then Error Non_positive_spot
  else if Float.(k <= 0.0)
  then Error Non_positive_strike
  else if Float.(t <= 1e-10)
  then (
    let intrinsic = Float.max (s -. k) 0.0 in
    Ok
      { european_price = intrinsic
      ; american_price = intrinsic
      ; early_exercise_premium = 0.0
      ; critical_price = k
      })
  else if Float.(sigma <= 1e-10)
  then (
    let fwd = s *. Float.exp (r *. t) in
    let v = Float.max (fwd -. k) 0.0 *. Float.exp (Float.neg r *. t) in
    Ok
      { european_price = v
      ; american_price = Float.max v (Float.max (s -. k) 0.0)
      ; early_exercise_premium = 0.0
      ; critical_price = k
      })
  else if Float.(r <= 0.0)
  then (
    (* With zero/negative carry, early exercise of a non-dividend American call
       is never optimal → American = European. (Guards the K_val = 1-e^{-rT} = 0
       singularity: the Python BAWPricer raises ZeroDivisionError here — a noted
       latent bug; r=0 is out of the BAW domain and not in the golden grid.) *)
    let c = bs_call ~s ~k ~tte:t ~vol:sigma ~rate:r in
    Ok
      { european_price = c
      ; american_price = c
      ; early_exercise_premium = 0.0
      ; critical_price = Float.infinity
      })
  else (
    (* BAW parameters (b = r for the non-dividend case). *)
    let m = 2.0 *. r /. (sigma *. sigma) in
    let n_val = 2.0 *. r /. (sigma *. sigma) in
    let k_val = 1.0 -. Float.exp (Float.neg r *. t) in
    let nm1 = n_val -. 1.0 in
    let q2 = (Float.neg nm1 +. Float.sqrt ((nm1 *. nm1) +. (4.0 *. m /. k_val))) /. 2.0 in
    (* Critical price S* via Newton-Raphson (numeric derivative — mirrors Python,
       including the two break conditions). *)
    let s_star = ref (k *. 1.5) in
    (try
       for _ = 1 to max_iter do
         let c_bs = bs_call ~s:!s_star ~k ~tte:t ~vol:sigma ~rate:r in
         let delta = bs_delta ~s:!s_star ~k ~tte:t ~vol:sigma ~rate:r in
         let rhs = c_bs +. ((1.0 -. delta) *. !s_star /. q2) in
         let f_val = !s_star -. k -. rhs in
         let eps = !s_star *. 1e-5 in
         let c_bs_up = bs_call ~s:(!s_star +. eps) ~k ~tte:t ~vol:sigma ~rate:r in
         let delta_up = bs_delta ~s:(!s_star +. eps) ~k ~tte:t ~vol:sigma ~rate:r in
         let rhs_up = c_bs_up +. ((1.0 -. delta_up) *. (!s_star +. eps) /. q2) in
         let f_up = !s_star +. eps -. k -. rhs_up in
         let f_prime = (f_up -. f_val) /. eps in
         if Float.(Float.abs f_prime < 1e-15) then raise_notrace Stdlib.Exit;
         let s_star_new = !s_star -. (f_val /. f_prime) in
         let s_star_new = Float.max (k *. 0.5) (Float.min s_star_new (k *. 10.0)) in
         if Float.(Float.abs (s_star_new -. !s_star) < tol)
         then (
           s_star := s_star_new;
           raise_notrace Stdlib.Exit);
         s_star := s_star_new
       done
     with
     | Stdlib.Exit -> ());
    let c_european = bs_call ~s ~k ~tte:t ~vol:sigma ~rate:r in
    let c_american =
      if Float.(s >= !s_star)
      then s -. k
      else (
        let a2 = !s_star /. q2 *. (1.0 -. bs_delta ~s:!s_star ~k ~tte:t ~vol:sigma ~rate:r) in
        let premium = a2 *. ((s /. !s_star) ** q2) in
        c_european +. premium)
    in
    let c_american = Float.max c_american (Float.max c_european 0.0) in
    Ok
      { european_price = c_european
      ; american_price = c_american
      ; early_exercise_premium = c_american -. c_european
      ; critical_price = !s_star
      })
