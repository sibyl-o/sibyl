(** SVI volatility surface parameterization.

    Implements Gatheral (2004) Stochastic Volatility Inspired model:
      w(k) = a + b * (rho * (k - m) + sqrt((k - m)^2 + sigma^2))

    where k = ln(strike/spot) (log-moneyness), w = iv^2 * tte (total variance).

    Port of Sibyl's Python vol_surface.py — same 5-parameter SVI formula,
    same feature extraction. Fitting uses Nelder-Mead (no scipy dependency). *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

(** SVI parameters (Gatheral 2004). *)
type params =
  { a : float      (** Overall variance level *)
  ; b : float      (** Wing slope *)
  ; rho : float    (** Skew direction, -1 < rho < 1 *)
  ; m : float      (** Log-moneyness of minimum variance *)
  ; sigma : float  (** Smile width, > 0 *)
  }
[@@deriving compare, sexp, yojson]

(** A single implied volatility observation. *)
type vol_point =
  { strike : float
  ; tte_years : float
  ; iv : float
  ; log_moneyness : float
  }
[@@deriving compare, sexp]

(** Evaluate SVI total variance w(k) at log-moneyness k. *)
let total_variance params k =
  let diff = k -. params.m in
  params.a +. (params.b *. ((params.rho *. diff) +. Float.sqrt ((diff *. diff) +. (params.sigma *. params.sigma))))

(** Interpolate implied volatility at (log_moneyness, tte).

    Returns iv = sqrt(w / tte). Returns [None] for nonfinite inputs/results,
    tte <= 0 or w < 0. Zero variance remains a valid degenerate value. *)
let interpolate_vol params ~log_moneyness ~tte =
  if not (Float.is_finite tte && Float.is_finite log_moneyness) || Float.(tte <= 0.0)
  then None
  else (
    let w = total_variance params log_moneyness in
    if not (Float.is_finite w) || Float.(w < 0.0) then None
    else (
      let iv = Float.sqrt (w /. tte) in
      if Float.is_finite iv then Some iv else None))

(** Extract 5 ML features from SVI params (matches Sibyl Python). *)
let extract_features params =
  let atm_level = total_variance params 0.0 in
  let skew = params.b *. params.rho in
  let curvature = params.b *. Float.sqrt (1.0 -. (params.rho *. params.rho)) in
  [ "vol_surface_atm_level", atm_level
  ; "vol_surface_skew", skew
  ; "vol_surface_curvature", curvature
  ; "vol_surface_min_variance_moneyness", params.m
  ; "vol_surface_smile_width", params.sigma
  ]

(** Extract features, returning NaN for None params. *)
let extract_features_or_nan = function
  | None ->
    [ "vol_surface_atm_level", Float.nan
    ; "vol_surface_skew", Float.nan
    ; "vol_surface_curvature", Float.nan
    ; "vol_surface_min_variance_moneyness", Float.nan
    ; "vol_surface_smile_width", Float.nan
    ]
  | Some p -> extract_features p

(* Nelder-Mead now lives in Math_utils for reuse by SABR/Heston. *)
let minimize = Math_utils.minimize

(** An observation the fit can use: finite positive strike, maturity and
    IV, finite log-moneyness, finite total variance. Rows that fail this
    (a vendor `iv = 0` placeholder, a NaN strike, a junk expiry) are
    DROPPED by [fit]; one bad row never vetoes the whole surface. *)
let is_valid_point (p : vol_point) =
  Float.is_finite p.strike && Float.(p.strike > 0.0)
  && Float.is_finite p.tte_years && Float.(p.tte_years > 0.0)
  && Float.is_finite p.iv && Float.(p.iv > 0.0)
  && Float.is_finite p.log_moneyness
  && Float.is_finite (p.iv *. p.iv *. p.tte_years)

(** Minimum number of valid observations for a 5-parameter SVI fit. *)
let min_fit_points = 6

(** Acceptance bar: total-variance RMSE / mean market total variance.
    Dimensionless, so 15% means the same thing at every variance scale. *)
let max_relative_rmse = 0.15

(** Run the optimizer on the valid observations and return the candidate
    params together with their relative RMSE — the number [fit]'s gate is
    applied to. [None] only when there is nothing to fit (bad spot, fewer
    than [min_fit_points] valid observations). Exposed so a replay tool
    can score a chain under any bar without re-implementing the fit. *)
let fit_candidate (points : vol_point list) ~(spot : float)
  : (params * float) option =
  let points = List.filter points ~f:is_valid_point in
  if List.length points < min_fit_points
     || not (Float.is_finite spot && Float.(spot > 0.0))
  then None
  else
    let points_arr = Array.of_list points in
    let n = Array.length points_arr in
    let n_f = Float.of_int n in
    (* Compute market total variances *)
    let market_w = Array.map points_arr ~f:(fun p -> p.iv *. p.iv *. p.tte_years) in
    let ks = Array.map points_arr ~f:(fun p ->
      if Float.(p.log_moneyness <> 0.0) then p.log_moneyness
      else Float.log (p.strike /. spot)) in
    (* Initial guess *)
    let median_w =
      let sorted = Array.sorted_copy market_w ~compare:Float.compare in
      sorted.(Array.length sorted / 2)
    in
    let x0 = [| median_w; 0.1; -0.3; 0.0; 0.1 |] in
    (* Objective with penalty constraints *)
    let objective x =
      let a = x.(0) and b = x.(1) and rho = x.(2) and m = x.(3) and s = x.(4) in
      let penalty =
        (if Float.(b <= 0.0) then 1e6 *. Float.abs b else 0.0)
        +. (if Float.(Float.abs rho >= 0.999) then 1e6 *. (Float.abs rho -. 0.999) else 0.0)
        +. (if Float.(s <= 0.0) then 1e6 *. Float.abs s else 0.0)
      in
      let p = { a; b; rho; m; sigma = s } in
      let mse = ref 0.0 in
      for i = 0 to n - 1 do
        let model_w = total_variance p ks.(i) in
        let diff = market_w.(i) -. model_w in
        mse := !mse +. (diff *. diff)
      done;
      !mse /. n_f +. penalty
    in
    let result = minimize ~f:objective ~x0 ~max_iter:2000 () in
    let p = { a = result.(0); b = result.(1); rho = result.(2)
            ; m = result.(3); sigma = result.(4) } in
    let residual = objective result in
    (* Every valid observation has w > 0 and n >= min_fit_points, so the
       mean is positive: no fallback branch is reachable here. *)
    let mean_w = ref 0.0 in
    for i = 0 to n - 1 do
      mean_w := !mean_w +. market_w.(i)
    done;
    let mean_w_val = !mean_w /. n_f in
    (* RMSE and mean_w have the same units. MSE / mean_w wrongly makes
       the acceptance threshold depend on the absolute variance scale. *)
    Some (p, Float.sqrt residual /. mean_w_val)

(** Does a fitted candidate clear the gate?

    Split out of [fit] so the predicate can be tested at values the optimizer
    cannot be made to produce on demand — specifically NaN, which is the one
    input where this function's structure matters.

    The POSITIVE form is the point, and it is what changed. The previous
    negative form — [if b <= 0.0 || abs rho >= 1.0 || sigma <= 0.0 || ... then
    None] — is false on NaN in every disjunct, so a NaN-parameter Nelder-Mead
    result sailed through all three shape constraints AND the threshold, and
    [not (Float.is_finite relative_rmse)] was the only thing between a diverged
    optimizer and an accepted surface. Deleting that one disjunct made the gate
    fail OPEN; measured, it left all thirteen tests green. A review leg named it.

    Written as a conjunction of the conditions that must HOLD, the same values
    fail closed by construction: NaN and +inf both fail [<= max_relative_rmse],
    and NaN fails [> 0.0]. Fail-open becomes fail-closed without relying on a
    reader noticing NaN semantics.

    WHICH FINITENESS CHECKS ARE LOAD-BEARING, corrected. An earlier version of
    this comment got it wrong in both directions and reviewers caught both:

    - [relative_rmse]: called belt-and-braces. It is NOT. [nan <= 0.15] and
      [+inf <= 0.15] are both false, so the bound does kill those — but
      [-inf <= 0.15] is TRUE, and [Float.is_finite] is the only thing that
      refuses it. "Removing it keeps the suite green" was a measurement of the
      TESTS, not a proof of redundancy; no test drives a negative score. An RMSE
      is a square root and should never be negative, but that is an invariant of
      [fit_candidate], not of this predicate.
    - [p.rho]: called load-bearing because "[< 1.0] admits infinities". False
      for the expression actually written: [Float.abs] makes both infinities
      [+inf], and [+inf < 1.0] is false, as is [abs nan < 1.0]. This call is
      genuinely redundant. Kept for symmetry with b and sigma, and so a future
      rewrite of the [abs] conjunct cannot quietly open a hole.

    Load-bearing, precisely — FIVE, not three. This list has now been wrong
    three times and five reviewers corrected it: [is_finite p.a] and
    [is_finite p.m] carry MORE weight than any other conjunct here, because [a]
    and [m] have no shape bound at all, so those calls are the only constraint
    on them and they refuse NaN and both infinities. [is_finite p.b] and
    [is_finite p.sigma] are load-bearing for +inf ONLY (NaN and -inf already die
    on [> 0.0], since [Float.(infinity > 0.0)] is true while the other two
    comparisons are false). [is_finite relative_rmse] is load-bearing for
    nothing now — see the two-sided bound below — and joins [is_finite p.rho]
    as redundant-but-retained, so that a future rewrite of the conjunct
    covering it cannot quietly open a hole.

    A FINITE NEGATIVE SCORE is refused too, by [relative_rmse >= 0.0]. Four
    reviewers named the inconsistency and were right: an earlier version
    refused -inf (via [is_finite]) while ACCEPTING -1.0, and defended that by
    saying a non-negative RMSE "is an invariant of [fit_candidate], not of this
    predicate" — which is verbatim the argument this docstring rejects two
    paragraphs down for [a] and [m]. A gate that declines to trust its producer
    cannot trust it selectively. With both bounds present every non-finite
    score dies on one of them: NaN on both, +inf on the upper, -inf on the
    lower.

    [a] and [m] are checked too, which they were not. They are unconstrained
    reals in SVI — [a] is a vertical shift, [m] a horizontal one — so there is
    no shape bound to catch a NaN in them, and a NaN [a] makes the surface NaN
    at every point. The argument that it is unreachable (a NaN [a] poisons the
    RMSE, which then fails the bound) applies equally to [b], [rho] and [sigma],
    which are checked anyway. Three legs pointed out the exemption contradicted
    this function's own fail-closed thesis. *)
let accepts_candidate (p : params) ~(relative_rmse : float) : bool =
  Float.is_finite relative_rmse
  && Float.is_finite p.a
  && Float.is_finite p.b
  && Float.is_finite p.rho
  && Float.is_finite p.m
  && Float.is_finite p.sigma
  && Float.(p.b > 0.0)
  && Float.(Float.abs p.rho < 1.0)
  && Float.(p.sigma > 0.0)
  && Float.(relative_rmse >= 0.0)
  && Float.(relative_rmse <= max_relative_rmse)

(** Fit SVI params to market observations via Nelder-Mead.

    Invalid observations (see [is_valid_point]) are dropped; at least
    [min_fit_points] valid ones must remain. Returns [None] when the
    candidate fails [accepts_candidate]: a non-finite parameter or score,
    b <= 0, |rho| >= 1, sigma <= 0, or a total-variance RMSE over mean market
    total variance exceeding [max_relative_rmse]. *)
let fit (points : vol_point list) ~(spot : float) : params option =
  match fit_candidate points ~spot with
  | None -> None
  | Some (p, relative_rmse) ->
    if accepts_candidate p ~relative_rmse then Some p else None

(** Fit quality diagnostics for SVI arbitrage checks. *)
type fit_diagnostics =
  { mse : float
  ; max_abs_error : float
  ; butterfly_violations : int
  ; calendar_violations : int
  ; fit_method : string
  }
[@@deriving compare, sexp]

(** Compute fit quality diagnostics: MSE, max error, butterfly arbitrage violations.

    Butterfly condition (Gatheral 2004): g(k) >= 0 where
      g = (1 - k w'/2w)^2 - w'^2/4 (1/w + 1/4) + w''/2

    A negative g(k) means the density is negative — calendar/butterfly arb. *)
let fit_quality (p : params) (ks : float array) (market_w : float array) : fit_diagnostics =
  let n = Array.length ks in
  let mse = ref 0.0 in
  let max_abs = ref 0.0 in
  let butterfly_violations = ref 0 in
  for i = 0 to n - 1 do
    let model_w = total_variance p ks.(i) in
    let err = Float.abs (market_w.(i) -. model_w) in
    mse := !mse +. (err *. err);
    if Float.(err > !max_abs) then max_abs := err;
    let k = ks.(i) in
    let w = Float.max 1e-12 model_w in
    let dk = 0.001 in
    let w_plus = total_variance p (k +. dk) in
    let w_minus = total_variance p (k -. dk) in
    let w_prime = (w_plus -. w_minus) /. (2.0 *. dk) in
    let w_double_prime = (w_plus -. 2.0 *. w +. w_minus) /. (dk *. dk) in
    let term1 = 1.0 -. k *. w_prime /. (2.0 *. w) in
    let g = (term1 *. term1) -. (w_prime *. w_prime /. 4.0) *. (1.0 /. w +. 0.25) +. (w_double_prime /. 2.0) in
    if Float.(g < -1e-8) then Int.incr butterfly_violations
  done;
  let n_f = Float.of_int n in
  { mse = !mse /. n_f
  ; max_abs_error = !max_abs
  ; butterfly_violations = !butterfly_violations
  ; calendar_violations = 0
  ; fit_method = "nelder_mead"
  }

(** Fit SVI params with diagnostics: returns (params, fit_diagnostics) option. *)
let fit_with_diagnostics (points : vol_point list) ~(spot : float) : (params * fit_diagnostics) option =
  match fit points ~spot with
  | None -> None
  | Some p ->
    (* Diagnose the set that was fitted: a dropped junk row must not
       enter the MSE that every downstream z-score is divided by. *)
    let points_arr = Array.of_list (List.filter points ~f:is_valid_point) in
    let ks = Array.map points_arr ~f:(fun pt ->
      if Float.(pt.log_moneyness <> 0.0) then pt.log_moneyness
      else Float.log (pt.strike /. spot)) in
    let market_w = Array.map points_arr ~f:(fun pt -> pt.iv *. pt.iv *. pt.tte_years) in
    let diag = fit_quality p ks market_w in
    Some (p, diag)

(** Analytical dw/dk — derivative of SVI total variance with respect to log-moneyness. *)
let total_variance_slope params k =
  let diff = k -. params.m in
  let disc = Float.sqrt ((diff *. diff) +. (params.sigma *. params.sigma)) in
  params.b *. (params.rho +. diff /. disc)
