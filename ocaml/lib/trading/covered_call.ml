(** Optimal covered call strike selection.

    For a long stock position, computes the optimal OTM call strike to sell
    as a covered call overlay.  Strike is placed at otm_factor × σ√T OTM
    from spot, balancing premium income against assignment risk.

    Reference:
      Israelov, R. & Nielsen, L.N. (2015). "Covered Calls Uncovered."
      Financial Analysts Journal, 71(6), 44-57. *)

open! Core
open Sibyl_contract.Instrument

(** Parameters for covered call strike selection. *)
type params =
  { spot : float
  ; sigma : float       (** Annualized implied volatility *)
  ; rate : float
  ; tau : float          (** Time to expiry in years *)
  ; otm_factor : float   (** 0.50 = half-sigma OTM, default *)
  }

(** Optimal strike = spot × exp(otm_factor × σ × √τ). *)
let optimal_strike (p : params) : float =
  p.spot *. Float.exp (p.otm_factor *. p.sigma *. Float.sqrt p.tau)

(** Expected premium from BS call price at optimal strike. *)
let expected_premium (p : params) : float =
  let strike = optimal_strike p in
  let bs_params = Sibyl_pricing.Black_scholes.{
    spot = p.spot; strike; tte = p.tau;
    vol = p.sigma; rate = p.rate; option_type = Call
  } in
  match Sibyl_pricing.Black_scholes.price bs_params with
  | Ok px -> px
  | Error _ -> 0.0

(** Breakeven: spot price where total P&L = 0.
    breakeven = spot - premium_received. *)
let breakeven (p : params) : float =
  p.spot -. expected_premium p

(** Max profit from the covered call position.
    max_profit = (strike - spot) + premium. *)
let max_profit (p : params) : float =
  let strike = optimal_strike p in
  let premium = expected_premium p in
  (strike -. p.spot) +. premium
