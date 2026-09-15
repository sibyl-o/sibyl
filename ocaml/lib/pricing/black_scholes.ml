(** Black-Scholes analytical pricing for European options.

    Implements the standard BS formula with full Greeks computation.
    All prices in dollars (float) internally — the caller converts
    to/from cents at the boundary.

    Reference: Black, F. & Scholes, M. (1973). "The Pricing of Options
    and Corporate Liabilities." Journal of Political Economy. *)

open! Core
open Sibyl_contract.Instrument

(** Input parameters for Black-Scholes pricing. *)
type params =
  { spot : float        (** Current underlying price *)
  ; strike : float      (** Option strike price *)
  ; tte : float         (** Time to expiry in years *)
  ; vol : float         (** Implied volatility (annualized) *)
  ; rate : float        (** Risk-free rate (annualized) *)
  ; option_type : option_type
  }

(** Black-Scholes output: price + full Greeks. *)
type result =
  { price : float
  ; greeks : Sibyl_contract.Greeks.t
  }

type error =
  | Non_positive_spot
  | Non_positive_strike
  | Non_positive_tte
  | Non_positive_vol
[@@deriving sexp]

(** Compute d1 and d2 for the BS formula. *)
let d1_d2 ~spot ~strike ~tte ~vol ~rate =
  let sqrt_t = Float.sqrt tte in
  let d1 =
    (Float.log (spot /. strike) +. ((rate +. (0.5 *. vol *. vol)) *. tte))
    /. (vol *. sqrt_t)
  in
  let d2 = d1 -. (vol *. sqrt_t) in
  d1, d2, sqrt_t

(** Validate BS inputs. *)
let validate params =
  if Float.(params.spot <= 0.0)
  then Error Non_positive_spot
  else if Float.(params.strike <= 0.0)
  then Error Non_positive_strike
  else if Float.(params.tte <= 0.0)
  then Error Non_positive_tte
  else if Float.(params.vol <= 0.0)
  then Error Non_positive_vol
  else Ok ()

(** Compute BS price and all Greeks for a European option.

    Returns [Error] for invalid inputs (non-positive spot, strike, tte, vol).
    The compiler forces the caller to handle the error case. *)
let price_and_greeks params : (result, error) Result.t =
  match validate params with
  | Error e -> Error e
  | Ok () ->
    let { spot; strike; tte; vol; rate; option_type } = params in
    let d1, d2, sqrt_t = d1_d2 ~spot ~strike ~tte ~vol ~rate in
    let nd1 = Math_utils.norm_cdf d1 in
    let nd2 = Math_utils.norm_cdf d2 in
    let nnd1 = Math_utils.norm_cdf (-.d1) in
    let nnd2 = Math_utils.norm_cdf (-.d2) in
    let pdf_d1 = Math_utils.norm_pdf d1 in
    let df = Float.exp (-. rate *. tte) in
    let price =
      match option_type with
      | Call -> (spot *. nd1) -. (strike *. df *. nd2)
      | Put -> (strike *. df *. nnd2) -. (spot *. nnd1)
    in
    let delta =
      match option_type with
      | Call -> nd1
      | Put -> nd1 -. 1.0
    in
    let gamma = pdf_d1 /. (spot *. vol *. sqrt_t) in
    let theta_annual =
      let common = -.(spot *. pdf_d1 *. vol) /. (2.0 *. sqrt_t) in
      match option_type with
      | Call -> common -. (rate *. strike *. df *. nd2)
      | Put -> common +. (rate *. strike *. df *. nnd2)
    in
    let theta = theta_annual /. 365.25 in  (* calendar year, matches Python *)
    let vega = spot *. pdf_d1 *. sqrt_t in
    let rho =
      match option_type with
      | Call -> strike *. tte *. df *. nd2
      | Put -> -.(strike *. tte *. df *. nnd2)
    in
    Ok
      { price
      ; greeks =
          { Sibyl_contract.Greeks.delta; gamma; theta; vega; rho }
      }

(** Compute second-order Greeks (vanna, volga, charm, speed, color).
    These describe how first-order Greeks change — essential for managing
    a professional options book. *)
let second_order_greeks params =
  match validate params with
  | Error _ -> Sibyl_contract.Greeks.second_order_zero
  | Ok () ->
    let { spot; strike; tte; vol; rate; option_type = _ } = params in
    let sqrt_t = Float.sqrt tte in
    let d1 = (Float.log (spot /. strike) +. ((rate +. 0.5 *. vol *. vol) *. tte)) /. (vol *. sqrt_t) in
    let d2 = d1 -. (vol *. sqrt_t) in
    let pdf_d1 = Math_utils.norm_pdf d1 in
    let df = Float.exp (-. rate *. tte) in
    let _ = df in
    (* Vanna = dDelta/dVol = -d2 * pdf(d1) / vol = dVega/dSpot *)
    let vanna = -. d2 *. pdf_d1 /. vol in
    (* Volga = dVega/dVol = vega * d1 * d2 / vol *)
    let vega = spot *. pdf_d1 *. sqrt_t in
    let volga = vega *. d1 *. d2 /. vol in
    (* Charm = -dDelta/dTime (per day) *)
    let charm_annual =
      -. pdf_d1 *. (2.0 *. rate *. tte -. d2 *. vol *. sqrt_t)
         /. (2.0 *. tte *. vol *. sqrt_t)
    in
    let charm = charm_annual /. 365.25 in
    (* Speed = dGamma/dSpot *)
    let gamma = pdf_d1 /. (spot *. vol *. sqrt_t) in
    let speed = -. gamma /. spot *. (d1 /. (vol *. sqrt_t) +. 1.0) in
    (* Color = dGamma/d elapsed calendar time (per day), the negative
       of the derivative with respect to remaining maturity. *)
    let color_annual =
      pdf_d1 /. (2.0 *. spot *. tte *. vol *. sqrt_t)
         *. (1.0 +. d1 *. (2.0 *. rate *. tte -. d2 *. vol *. sqrt_t)
                                               /. (vol *. sqrt_t))
    in
    let color = color_annual /. 365.25 in
    Sibyl_contract.Greeks.{ vanna; volga; charm; speed; color }

(** Convenience: price only (discards Greeks). *)
let price params =
  Result.map (price_and_greeks params) ~f:(fun r -> r.price)

(** Convenience: Greeks only (discards price). *)
let greeks params =
  Result.map (price_and_greeks params) ~f:(fun r -> r.greeks)

(** Implied volatility via Newton-Raphson.

    Given a market price, find the vol that reproduces it under BS.
    Returns [None] if convergence fails within [max_iter] iterations. *)
let implied_vol
  ~spot
  ~strike
  ~tte
  ~rate
  ~option_type
  ~market_price
  ?(max_iter = 100)
  ?(tol = 1e-8)
  ()
  =
  (* No-progress detection: if vol isn't meaningfully changing between iters,
     the solver is oscillating at a clamp boundary and will never converge.
     Track 2 prior vols and bail when |new - prior| < tol * vol for 2 iters. *)
  let rec newton vol iter ~prev_vol ~stalled_count =
    if iter >= max_iter
    then None
    else (
      let params = { spot; strike; tte; vol; rate; option_type } in
      match price_and_greeks params with
      | Error _ -> None
      | Ok result ->
        let diff = result.price -. market_price in
        if Float.(Float.abs diff < tol)
        then Some vol
        else if Float.(result.greeks.vega < 1e-12)
        then None (* vega too small — can't converge *)
        else (
          let new_vol = vol -. (diff /. result.greeks.vega) in
          let new_vol = Float.max 0.001 (Float.min 10.0 new_vol) in
          let stalled =
            Float.(Float.abs (new_vol -. prev_vol) < tol *. Float.max vol 1e-6)
          in
          let new_stalled = if stalled then stalled_count + 1 else 0 in
          if new_stalled >= 2 then None  (* no-progress *)
          else newton new_vol (iter + 1) ~prev_vol:vol ~stalled_count:new_stalled))
  in
  newton 0.5 0 ~prev_vol:Float.nan ~stalled_count:0
