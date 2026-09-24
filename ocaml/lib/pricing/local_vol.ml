(** Dupire local volatility model.

    Derives the local volatility surface σ_L(K,T) from the implied
    volatility surface using Dupire's formula:

      σ_L²(K,T) = (∂w/∂T) / ((1 - k/(2w) · ∂w/∂k)²
                    - 1/4·(1/4 + 1/w)·(∂w/∂k)² + 1/2·∂²w/∂k²)

    where w = σ²·T (total variance), k = ln(K/S) (log-moneyness).

    Local vol is the instantaneous vol at each (spot, time) that makes
    the market consistent with observed option prices. It's the standard
    model for exotic pricing and delta hedging accuracy.

    Reference: Dupire (1994), "Pricing with a Smile" *)

open! Core

(** Local volatility at a given (log_moneyness, tte) from SVI params. *)
let local_vol (params : Vol_surface.params) ~log_moneyness:k ~tte:t =
  if not (Float.is_finite t && Float.is_finite k) || Float.(t <= 0.001) then None
  else
    let w = Vol_surface.total_variance params k in
    if not (Float.is_finite w) || Float.(w <= 0.0) then None
    else begin
      (* Partial derivatives of total variance w.r.t. log-moneyness *)
      let dk = 0.001 in
      let w_plus = Vol_surface.total_variance params (k +. dk) in
      let w_minus = Vol_surface.total_variance params (k -. dk) in
      let dw_dk = (w_plus -. w_minus) /. (2.0 *. dk) in
      let d2w_dk2 = (w_plus -. 2.0 *. w +. w_minus) /. (dk *. dk) in

      (* For dw/dT: SVI is a single-tenor model, so we approximate
         dw/dT ≈ w/T (flat term structure assumption).
         A proper multi-tenor model (eSSVI) would give exact dw/dT. *)
      let dw_dt = w /. t in

      (* Dupire denominator: the density factor g(k) of Gatheral/Jacquier
         (2014), equation (2.1), is the WHOLE sum term1² + term2 + term3.
         term1² already contains k²w'²/(4w²), so term2 must not add it
         again (the pre-2026-09-15 form did, double-counting it). *)
      let term1 = 1.0 -. (k *. dw_dk /. (2.0 *. w)) in
      let term2 = -. (dw_dk *. dw_dk /. 4.0) *. (0.25 +. (1.0 /. w)) in
      let term3 = d2w_dk2 /. 2.0 in
      let denom = (term1 *. term1) +. term2 +. term3 in

      if not (Float.is_finite denom) || Float.(denom <= 0.0)
      then None  (* invalid density or butterfly violation *)
      else begin
        let local_var = dw_dt /. denom in
        if not (Float.is_finite local_var) || Float.(local_var <= 0.0) then None
        else Some (Float.sqrt local_var)
      end
    end

(** Compute local vol surface as a grid (moneyness × tte). *)
type local_vol_grid =
  { moneyness_points : float array   (** log-moneyness grid *)
  ; tte_points : float array         (** time-to-expiry grid *)
  ; values : float array array       (** local_vol[i][j] for moneyness[i], tte[j] *)
  ; n_valid : int                    (** number of non-NaN points *)
  }

let compute_grid (params : Vol_surface.params)
    ?(moneyness_range = (-0.3, 0.3))
    ?(n_moneyness = 20)
    ?(tte_range = (0.02, 0.25))   (* 1 week to 3 months *)
    ?(n_tte = 10)
    () : local_vol_grid =
  let (k_min, k_max) = moneyness_range in
  let (t_min, t_max) = tte_range in
  let dk = (k_max -. k_min) /. Float.of_int (n_moneyness - 1) in
  let dt = (t_max -. t_min) /. Float.of_int (n_tte - 1) in

  let ks = Array.init n_moneyness ~f:(fun i -> k_min +. Float.of_int i *. dk) in
  let ts = Array.init n_tte ~f:(fun j -> t_min +. Float.of_int j *. dt) in

  let n_valid = ref 0 in
  let values = Array.init n_moneyness ~f:(fun i ->
    Array.init n_tte ~f:(fun j ->
      match local_vol params ~log_moneyness:ks.(i) ~tte:ts.(j) with
      | Some v -> Int.incr n_valid; v
      | None -> Float.nan
    )
  ) in

  { moneyness_points = ks; tte_points = ts; values; n_valid = !n_valid }

(** Extract local vol features for ML consumption.
    - ATM local vol (moneyness=0)
    - Local vol skew (difference between OTM put and OTM call local vol)
    - Local vol term structure (near vs far tte) *)
let extract_features (params : Vol_surface.params) =
  let atm_near = local_vol params ~log_moneyness:0.0 ~tte:0.05 in  (* ~2 weeks *)
  let atm_far = local_vol params ~log_moneyness:0.0 ~tte:0.20 in   (* ~2.5 months *)
  let otm_put = local_vol params ~log_moneyness:(-0.10) ~tte:0.10 in
  let otm_call = local_vol params ~log_moneyness:0.10 ~tte:0.10 in

  let or_nan = Option.value ~default:Float.nan in
  [ "local_vol_atm_near", or_nan atm_near
  ; "local_vol_atm_far", or_nan atm_far
  ; "local_vol_term_slope", (or_nan atm_far -. or_nan atm_near)
  ; "local_vol_skew", (or_nan otm_put -. or_nan otm_call)
  ]
