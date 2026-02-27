(** Greeks validator — bounds checking for Black-Scholes inputs and outputs.

    Two layers:
    1. Input validation: catches bad spot/vol/tte before BS computation
    2. Output validation: catches unreasonable per-unit Greeks after computation

    Violations are diagnostic (logged, not kill-switch triggers).
    Optional clamping provides graceful degradation. *)

open! Core

type bounds =
  { max_abs_delta_per_unit : float (** Default 1.5 *)
  ; max_abs_gamma_per_unit : float (** Default 0.10 *)
  ; max_abs_vega_per_unit : float (** Default 100.0 *)
  ; max_abs_theta_per_unit : float (** Default 50.0 *)
  ; min_spot : float (** Default 0.01 *)
  ; max_vol : float (** Default 5.0 = 500% *)
  ; min_tte_years : float (** Default 0.001 ≈ 8 hours *)
  }
[@@deriving sexp]

let default_bounds =
  { max_abs_delta_per_unit = 1.5
  ; max_abs_gamma_per_unit = 0.10
  ; max_abs_vega_per_unit = 100.0
  ; max_abs_theta_per_unit = 50.0
  ; min_spot = 0.01
  ; max_vol = 5.0
  ; min_tte_years = 0.001
  }
;;

type violation =
  { field : string (** "delta" | "gamma" | "spot" | "vol" | "tte" *)
  ; value : float
  ; bound : float
  ; instrument : string
  }
[@@deriving sexp]

(** Validate Black-Scholes inputs before computation.
    Returns empty list if all inputs are within bounds. *)
let validate_inputs
  (bounds : bounds)
  ~(spot : float)
  ~(vol : float)
  ~(tte : float)
  ~(instrument : string)
  : violation list
  =
  let violations = ref [] in
  if Float.(spot < bounds.min_spot)
  then
    violations
    := { field = "spot"; value = spot; bound = bounds.min_spot; instrument }
       :: !violations;
  if Float.(vol <= 0.0)
  then
    violations
    := { field = "vol"; value = vol; bound = 0.0; instrument } :: !violations
  else if Float.(vol > bounds.max_vol)
  then
    violations
    := { field = "vol"; value = vol; bound = bounds.max_vol; instrument }
       :: !violations;
  if Float.(tte < bounds.min_tte_years)
  then
    violations
    := { field = "tte"; value = tte; bound = bounds.min_tte_years; instrument }
       :: !violations;
  List.rev !violations
;;

(** Validate per-unit Greeks after computation.
    Checks |greek / abs_qty| against per-unit bounds. *)
let validate_greeks
  (bounds : bounds)
  ~(greeks : Sibyl_contract.Greeks.t)
  ~(quantity : int)
  ~(instrument : string)
  : violation list
  =
  let abs_qty = Float.of_int (max 1 (Int.abs quantity)) in
  let violations = ref [] in
  let check field value bound =
    if Float.(Float.abs value /. abs_qty > bound)
    then violations := { field; value; bound; instrument } :: !violations
  in
  check "delta" greeks.delta bounds.max_abs_delta_per_unit;
  check "gamma" greeks.gamma bounds.max_abs_gamma_per_unit;
  check "vega" greeks.vega bounds.max_abs_vega_per_unit;
  check "theta" greeks.theta bounds.max_abs_theta_per_unit;
  List.rev !violations
;;

(** Clamp Greeks to [-bound * abs_qty, +bound * abs_qty] per field.
    Returns a new Greeks.t with clamped values. *)
let clamp_greeks
  (bounds : bounds)
  ~(greeks : Sibyl_contract.Greeks.t)
  ~(quantity : int)
  : Sibyl_contract.Greeks.t
  =
  let abs_qty = Float.of_int (max 1 (Int.abs quantity)) in
  let clamp value bound =
    let limit = bound *. abs_qty in
    Float.clamp_exn value ~min:(-.limit) ~max:limit
  in
  { delta = clamp greeks.delta bounds.max_abs_delta_per_unit
  ; gamma = clamp greeks.gamma bounds.max_abs_gamma_per_unit
  ; theta = clamp greeks.theta bounds.max_abs_theta_per_unit
  ; vega = clamp greeks.vega bounds.max_abs_vega_per_unit
  ; rho = greeks.rho
  }
;;

(** Validate and optionally clamp Greeks in one call.
    Returns (possibly clamped greeks, list of violations). *)
let validated_greeks
  (bounds : bounds)
  ~(greeks : Sibyl_contract.Greeks.t)
  ~(quantity : int)
  ~(instrument : string)
  ~(clamp : bool)
  : Sibyl_contract.Greeks.t * violation list
  =
  let violations = validate_greeks bounds ~greeks ~quantity ~instrument in
  match violations with
  | [] -> greeks, []
  | _ when clamp -> clamp_greeks bounds ~greeks ~quantity, violations
  | _ -> greeks, violations
;;
