(** SABR stochastic volatility model (Hagan et al. 2002, β=1 lognormal).

    Provides smile-aware implied volatility with explicit skew and vol-of-vol
    parameters — a stepping stone from SVI (static) toward Heston (full SDE).

    Three core operations:
    1. [implied_vol] — Hagan formula for σ_BS(K, F, T)
    2. [calibrate] — fit (α, ρ, ν) from market vol observations
    3. [price] — SABR IV → Black-Scholes price

    β is fixed at 1 (lognormal backbone). *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

(** SABR parameters (Hagan et al. 2002, β=1 lognormal). *)
type params =
  { alpha : float   (** ATM vol level *)
  ; rho : float     (** Spot-vol correlation, -1 < ρ < 1 *)
  ; nu : float      (** Vol of vol, ≥ 0 *)
  }
[@@deriving compare, sexp, yojson]

(** Hagan formula: SABR implied vol at forward F, strike K, time T.
    Uses β=1 (lognormal) simplification. Returns None if inputs degenerate. *)
let implied_vol params ~f ~k ~tte =
  if Float.(tte <= 0.0) || Float.(f <= 0.0) || Float.(k <= 0.0)
  then None
  else if Float.(params.alpha <= 0.0)
  then None
  else (
    let { alpha; rho; nu } = params in
    let log_fk = Float.log (f /. k) in
    (* ATM case: K ≈ F — use limit form to avoid 0/0 *)
    if Float.(Float.abs log_fk < 1e-10)
    then (
      (* σ_ATM = α * [1 + ((2 - 3ρ²)/24 * ν² + ρνα/(4F)) * T]
         Standard Hagan β=1 formula — no α²/(24F²) term for lognormal backbone *)
      let correction =
        ((2.0 -. 3.0 *. rho *. rho) /. 24.0 *. nu *. nu)
        +. (rho *. nu *. alpha /. 4.0)
      in
      Some (alpha *. (1.0 +. correction *. tte)))
    else (
      (* General case. Hagan β=1: z = (ν/α)·ln(F/K). For general β it carries a
         (FK)^((1-β)/2) factor, which is 1 at β=1 — multiplying by √(FK) here was
         a bug that scaled z by ~F (≈100), exploding the OTM smile ~5×. The
         existing qualitative tests (skew direction, positivity) all still passed
         because they never checked an absolute IV. *)
      let z = nu /. alpha *. log_fk in
      (* x(z) = ln((√(1 - 2ρz + z²) + z - ρ) / (1 - ρ)) *)
      let disc_sq = 1.0 -. 2.0 *. rho *. z +. z *. z in
      if Float.(disc_sq < 0.0) then Some alpha  (* degenerate — fall back to ATM *)
      else
      let disc = Float.sqrt disc_sq in
      let x_z = Float.log ((disc +. z -. rho) /. (1.0 -. rho)) in
      if Float.(Float.abs x_z < 1e-12)
      then Some alpha  (* degenerate — fall back to ATM *)
      else (
        let z_over_xz = z /. x_z in
        (* Standard Hagan β=1 correction — no α²(2-3ρ²)/(24FK) term for lognormal *)
        let correction =
          ((2.0 -. 3.0 *. rho *. rho) /. 24.0 *. nu *. nu)
          +. (rho *. nu *. alpha /. 4.0)
        in
        Some (alpha *. z_over_xz *. (1.0 +. correction *. tte)))))

(** Check that SABR wings are well-behaved: implied vol is positive at ±3σ.

    Returns [false] if any input is degenerate or if wing IVs are not positive.
    Use this after calibration to detect explosive vol-of-vol regimes. *)
let wing_check params ~f ~tte =
  if Float.(tte <= 0.0) || Float.(f <= 0.0) || Float.(params.alpha <= 0.0)
  then false
  else
    let sigma_atm = match implied_vol params ~f ~k:f ~tte with
      | None -> 0.50
      | Some iv -> iv
    in
    let check_strike s =
      match implied_vol params ~f ~k:s ~tte with
      | None -> false
      | Some iv -> Float.(iv > 0.0)
    in
    let up = f *. Float.exp (3.0 *. sigma_atm *. Float.sqrt tte) in
    let down = f *. Float.exp (Float.neg 3.0 *. sigma_atm *. Float.sqrt tte) in
    check_strike up && check_strike down

(** Calibrate SABR (α, ρ, ν) from market vol observations via Nelder-Mead.
    Requires ≥ 4 points. Returns None if calibration fails. *)
let calibrate (points : Vol_surface.vol_point list) ~(spot : float) ~(rate : float) : params option =
  if List.length points < 4 then None
  else
    let points_arr = Array.of_list points in
    let n = Array.length points_arr in
    let n_f = Float.of_int n in
    (* Compute forward price for each point *)
    let forwards = Array.map points_arr ~f:(fun p ->
      spot *. Float.exp (rate *. p.tte_years)) in
    (* ATM vol as initial alpha guess *)
    let atm_vol =
      let sum = Array.fold points_arr ~init:0.0 ~f:(fun acc p -> acc +. p.iv) in
      sum /. n_f
    in
    let x0 = [| atm_vol; -0.3; 0.3 |] in
    let objective x =
      let alpha = x.(0) and rho = x.(1) and nu = x.(2) in
      (* Penalty for invalid params *)
      let penalty =
        (if Float.(alpha <= 0.0) then 1e6 *. Float.abs alpha else 0.0)
        +. (if Float.(Float.abs rho >= 0.999) then 1e6 *. (Float.abs rho -. 0.999) else 0.0)
        +. (if Float.(nu < 0.0) then 1e6 *. Float.abs nu else 0.0)
      in
      let p = { alpha; rho; nu } in
      let mse = ref 0.0 in
      for i = 0 to n - 1 do
        let pt = points_arr.(i) in
        let fwd = forwards.(i) in
        match implied_vol p ~f:fwd ~k:pt.strike ~tte:pt.tte_years with
        | Some model_iv ->
          let diff = model_iv -. pt.iv in
          mse := !mse +. (diff *. diff)
        | None ->
          mse := !mse +. 1.0  (* large penalty for degenerate *)
      done;
      !mse /. n_f +. penalty
    in
    let result = Math_utils.minimize ~f:objective ~x0 ~max_iter:3000 ~tol:1e-10 () in
    let p = { alpha = result.(0); rho = result.(1); nu = result.(2) } in
    let residual = objective result in
    if Float.(p.alpha <= 0.0) || Float.(Float.abs p.rho >= 1.0) || Float.(residual > 0.01)
    then None
    else Some p

(** Price an option using SABR IV → Black-Scholes.
    Returns None if SABR IV or BS price fails. *)
let price params ~spot ~strike ~tte ~rate ~option_type =
  let fwd = spot *. Float.exp (rate *. tte) in
  match implied_vol params ~f:fwd ~k:strike ~tte with
  | None -> None
  | Some iv ->
    let bs_params = Black_scholes.{ spot; strike; tte; vol = iv; rate; option_type } in
    (match Black_scholes.price bs_params with
     | Ok p -> Some p
     | Error _ -> None)
