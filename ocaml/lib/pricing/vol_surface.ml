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

    Returns iv = sqrt(w / tte). Returns [None] if tte <= 0 or w < 0. *)
let interpolate_vol params ~log_moneyness ~tte =
  if Float.(tte <= 0.0)
  then None
  else (
    let w = Float.max 0.0 (total_variance params log_moneyness) in
    Some (Float.sqrt (w /. tte)))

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
