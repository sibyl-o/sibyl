(** Non-dividend American call pricing. Nonnegative rates reduce exactly to
    European Black-Scholes. Negative rates use a recombining CRR tree with
    a convergence check; no finite-boundary BAW approximation is needed. *)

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
  ; critical_price : float
      (** S* — spot above which exercise is optimal. [infinity] carries TWO
          different meanings and callers cannot tell them apart: at rate >= 0 it
          is the fact that early exercise is never optimal, so no boundary
          exists; in the negative-rate CRR branch it means NOT COMPUTED — a
          finite boundary does exist there, a tree at one spot just does not
          identify it. handlers.ml maps both to JSON null, conflating them
          further. Pinned in test_pricing.ml so the overload is visible rather
          than inferred; the honest fix is a variant, not a sentinel. *)
  }
[@@deriving sexp]

type error =
  | Non_positive_spot
  | Non_positive_strike
  | Tree_not_converged
[@@deriving sexp]

let bs_call ~s ~k ~tte ~vol ~rate =
  if Float.(tte <= 0.0 || vol <= 0.0)
  then Float.max (s -. k *. Float.exp (-.rate *. tte)) 0.0
  else
    let d1, d2, _ = Black_scholes.d1_d2 ~spot:s ~strike:k ~tte ~vol ~rate in
    s *. Math_utils.norm_cdf d1 -. k *. Float.exp (-.rate *. tte) *. Math_utils.norm_cdf d2

(* A tree at one spot computes value, not a full exercise boundary. *)
let crr_call ~s ~k ~tte ~vol ~rate ~steps =
  let dt = tte /. Float.of_int steps in
  let u = Float.exp (vol *. Float.sqrt dt) in
  let d = 1.0 /. u in
  let prob = (Float.exp (rate *. dt) -. d) /. (u -. d) in
  if not (Float.is_finite prob) || Float.(prob < 0.0 || prob > 1.0) then None
  else
    let values = Array.init (steps + 1) ~f:(fun j ->
      Float.max (s *. (u ** Float.of_int (2 * j - steps)) -. k) 0.0) in
    let discount = Float.exp (-.rate *. dt) in
    for i = steps - 1 downto 0 do
      for j = 0 to i do
        let exercise = Float.max (s *. (u ** Float.of_int (2 * j - i)) -. k) 0.0 in
        let continuation = discount *. (prob *. values.(j + 1) +. (1.0 -. prob) *. values.(j)) in
        values.(j) <- Float.max exercise continuation
      done
    done;
    Some values.(0)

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
      ; early_exercise_premium = Float.max v (Float.max (s -. k) 0.0) -. v
      ; critical_price = (if Float.(r < 0.0) then k else Float.infinity)
      })
  else if Float.(r >= 0.0)
  then (
    (* Non-dividend calls are never exercised early at nonnegative rates. *)
    let c = bs_call ~s ~k ~tte:t ~vol:sigma ~rate:r in
    Ok
      { european_price = c
      ; american_price = c
      ; early_exercise_premium = 0.0
      ; critical_price = Float.infinity
      })
  else (
    let european_price = bs_call ~s ~k ~tte:t ~vol:sigma ~rate:r in
    let rec converge steps previous =
      match crr_call ~s ~k ~tte:t ~vol:sigma ~rate:r ~steps with
      | Some value when Float.is_finite value ->
        (match previous with
         | Some prev when Float.(Float.abs (value -. prev) <= 1e-4 *. Float.max 1.0 value) ->
           let american_price = Float.max european_price (Float.max (s -. k) value) in
           Ok {european_price; american_price;
               early_exercise_premium = american_price -. european_price;
               (* A tree at one spot does not identify the full boundary. *)
               critical_price = Float.infinity}
         | _ when steps < 4096 -> converge (steps * 2) (Some value)
         | _ -> Error Tree_not_converged)
      | _ when steps < 4096 -> converge (steps * 2) None
      | _ -> Error Tree_not_converged
    in
    converge 512 None)
