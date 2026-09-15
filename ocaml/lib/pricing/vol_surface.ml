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

(** Fit SVI params to market observations via Nelder-Mead.

    Requires >= 6 finite, positive observations. Returns None if the
    total-variance RMSE divided by mean market total variance exceeds 15%. *)
let fit (points : vol_point list) ~(spot : float) : params option =
  let valid_point p =
    Float.is_finite p.strike && Float.(p.strike > 0.0)
    && Float.is_finite p.tte_years && Float.(p.tte_years > 0.0)
    && Float.is_finite p.iv && Float.(p.iv > 0.0)
    && Float.is_finite p.log_moneyness
    && Float.is_finite (p.iv *. p.iv *. p.tte_years)
  in
  if List.length points < 6
     || not (Float.is_finite spot && Float.(spot > 0.0))
     || not (List.for_all points ~f:valid_point)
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
    (* Validate: b > 0, |rho| < 1, sigma > 0, relative residual < 15% *)
    let residual = objective result in
    (* Compute mean market total variance for relative threshold *)
    let mean_w = ref 0.0 in
    for i = 0 to n - 1 do
      mean_w := !mean_w +. market_w.(i)
    done;
    let mean_w_val = if n > 0 then !mean_w /. n_f else 1.0 in
    (* RMSE and mean_w have the same units. MSE / mean_w wrongly makes
       the acceptance threshold depend on the absolute variance scale. *)
    let relative_residual = if Float.(mean_w_val > 0.0)
      then Float.sqrt residual /. mean_w_val else Float.infinity in
    if Float.(p.b <= 0.0) || Float.(Float.abs p.rho >= 1.0)
       || Float.(p.sigma <= 0.0) || not (Float.is_finite relative_residual)
       || Float.(relative_residual > 0.15)
    then None
    else Some p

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
    let points_arr = Array.of_list points in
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
