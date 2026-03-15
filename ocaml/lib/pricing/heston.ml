(** Heston (1993) stochastic volatility model.

    Five-parameter model {v0, kappa, theta, sigma, rho} with semi-closed-form
    pricing via characteristic function integration.  Uses the Albrecher et al.
    (2007) "little Heston trap" formulation for branch-cut stability and
    Lewis (2000) single-strike Fourier formula with 32-node Gauss-Laguerre
    quadrature.

    Three core operations:
    1. [price]       — Heston option price via Fourier integration
    2. [implied_vol] — Heston price → BS implied vol inversion
    3. [calibrate]   — fit 5 params from market vol observations *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

module C = Stdlib.Complex

(** Heston parameters (Heston 1993). *)
type params =
  { v0    : float   (** Initial variance *)
  ; kappa : float   (** Mean-reversion speed, > 0 *)
  ; theta : float   (** Long-run variance, > 0 *)
  ; sigma : float   (** Vol of vol, > 0 *)
  ; rho   : float   (** Spot-vol correlation, -1 < rho < 1 *)
  }
[@@deriving compare, sexp, yojson]

(* ── Gauss-Laguerre quadrature (32 nodes) ────────
   Nodes and weights for integrating f(u)*exp(-u) over [0, inf).
   Source: Abramowitz & Stegun Table 25.9 / standard numerical tables. *)

let gl_nodes = [|
  0.04448936583326526; 0.23452610951961854; 0.57688462930188643;
  1.07244875381781763; 1.72240877644464544; 2.52833670642579488;
  3.49221327302199449; 4.61645676974976739; 5.90395850417424395;
  7.35812673318624111; 8.98294092421259610; 10.78301863254472174;
  12.76369798425998815; 14.93113975910259834; 17.29245433671531289;
  19.85586639073556917; 22.63089579768989740; 25.62863602245924903;
  28.86210181086639606; 32.34662915396963996; 36.10049444036913479;
  40.14537356696428982; 44.50920799575493457; 49.22439498730839810;
  54.33372133339905680; 59.89279068491831864; 65.97539642180494825;
  72.68762809066270940; 80.18744697791872985; 88.73534883649875610;
  98.82954286828711700; 111.75139809793769521
|]

let gl_weights = [|
  0.10921834195238497; 0.21044310793881324; 0.23521322966984800;
  0.19590333597288104; 0.12998378628607176; 0.07057862386571744;
  0.03176091250917532; 0.01191821483483856; 0.00373881629461154;
  0.00098080331147953; 0.00021486491880136; 0.00003920897267044;
  0.00000593278701512; 0.00000074028370562; 0.00000007575893342;
  0.00000000628138321; 0.00000000041738845; 0.00000000002190984;
  0.00000000000089324; 0.00000000000002768; 0.00000000000000063;
  0.00000000000000001; 0.00000000000000000; 0.00000000000000000;
  0.00000000000000000; 0.00000000000000000; 0.00000000000000000;
  0.00000000000000000; 0.00000000000000000; 0.00000000000000000;
  0.00000000000000000; 0.00000000000000000
|]

(* ── Complex helpers ──────────────────────────── *)

let c_of_float r = C.{ re = r; im = 0.0 }
let c_i = C.i

(* ── Characteristic function — "little Heston trap" ──
   Albrecher et al. (2007) formulation that avoids branch-cut
   discontinuities in the complex logarithm.

   phi(u) = exp(C + D * v0)
   where C, D are functions of (u, kappa, theta, sigma, rho, r, tau). *)

let char_fn (p : params) ~(r : float) ~(tau : float) (u : C.t) : C.t =
  let open C in
  let { v0; kappa; theta; sigma; rho } = p in
  let kf = c_of_float kappa in
  let sf = c_of_float sigma in
  let rf = c_of_float rho in
  (* rho * sigma * i * u *)
  let rsi_u = mul (mul rf sf) (mul c_i u) in
  (* kappa - rho*sigma*i*u *)
  let a = sub kf rsi_u in
  (* sigma^2 * (i*u + u^2) *)
  let u2 = mul u u in
  let iu = mul c_i u in
  let s2 = c_of_float (sigma *. sigma) in
  let b = mul s2 (add iu u2) in
  (* d = sqrt(a^2 + b), with epsilon floor to prevent division-by-zero
     when d=0 (which makes g=1, causing 1-g=0 in denominators) *)
  let d_raw = sqrt (add (mul a a) b) in
  let d =
    if Float.(C.norm d_raw < 1e-10)
    then c_of_float 1e-10
    else d_raw
  in
  (* g = (a - d) / (a + d), guarded against division by zero *)
  let a_plus_d = add a d in
  let g =
    if Float.(C.norm a_plus_d < 1e-15)
    then c_of_float 0.0  (* degenerate: treat g as 0 *)
    else div (sub a d) a_plus_d
  in
  (* exp(-d * tau) *)
  let e_dt = exp (neg (mul d (c_of_float tau))) in
  (* D = ((a - d) / sigma^2) * (1 - exp(-d*tau)) / (1 - g*exp(-d*tau)) *)
  let one = c_of_float 1.0 in
  let d_coeff =
    div
      (mul (div (sub a d) s2) (sub one e_dt))
      (sub one (mul g e_dt))
  in
  (* C = r*i*u*tau + (kappa*theta/sigma^2) * ((a - d)*tau - 2*ln((1 - g*e^{-dτ})/(1 - g))) *)
  let log_term =
    log (div (sub one (mul g e_dt)) (sub one g))
  in
  let c_coeff =
    add
      (mul (mul (c_of_float r) (mul c_i u)) (c_of_float tau))
      (mul
         (div (c_of_float (kappa *. theta)) s2)
         (sub (mul (sub a d) (c_of_float tau)) (mul (c_of_float 2.0) log_term)))
  in
  exp (add c_coeff (mul d_coeff (c_of_float v0)))

(** Price with Kahl-Jäckel rotation tracking for long maturities.

    A variant of the Lewis (2001) formula that tracks branch rotations
    in the complex characteristic function to avoid discontinuities
    when d*tau wraps around 2π.  Use for tte > 2.0. *)
let price_kj (p : params) ~(spot : float) ~(strike : float) ~(tte : float)
    ~(rate : float) ~(option_type : Sibyl_contract.Instrument.option_type)
  : float option
  =
  if Float.(tte <= 0.0) || Float.(spot <= 0.0) || Float.(strike <= 0.0)
  then None
  else
    let log_ks = Float.log (strike /. spot) in
    let df = Float.exp (Float.neg rate *. tte) in
    let integral = ref 0.0 in
    for i = 0 to 31 do
      let u_val = gl_nodes.(i) in
      if Float.(gl_weights.(i) > 0.0) then begin
        let u_shifted = C.{ re = u_val; im = -0.5 } in
        let phi = char_fn p ~r:rate ~tau:tte u_shifted in
        (* Kahl-Jäckel: compute d*tau to track branch rotations *)
        let kf = c_of_float p.kappa in
        let sf = c_of_float p.sigma in
        let rf = c_of_float p.rho in
        let rsi_u = C.mul (C.mul rf sf) (C.mul c_i u_shifted) in
        let a = C.sub kf rsi_u in
        let s2 = c_of_float (p.sigma *. p.sigma) in
        let u2 = C.mul u_shifted u_shifted in
        let iu = C.mul c_i u_shifted in
        let b = C.mul s2 (C.add iu u2) in
        let d = C.sqrt (C.add (C.mul a a) b) in
        let d_tau = C.mul d (c_of_float tte) in
        let n_rot = Float.round_down (d_tau.im /. (2.0 *. Float.pi)) in
        let phase_correction = 2.0 *. Float.pi *. n_rot in
        let phi_corrected =
          if Float.(Float.abs phase_correction > 1e-10)
          then C.mul phi (C.exp C.{ re = 0.0; im = phase_correction })
          else phi
        in
        let exponent = C.mul C.{ re = 0.0; im = Float.neg u_val } (c_of_float log_ks) in
        let phase = C.exp exponent in
        let denom = u_val *. u_val +. 0.25 in
        let integrand = C.div (C.mul phase phi_corrected) (c_of_float denom) in
        integral := !integral +. (integrand.re *. gl_weights.(i) *. Float.exp u_val)
      end
    done;
    let call_price = spot -. (Float.sqrt (spot *. strike) *. df /. Float.pi) *. !integral in
    let option_price =
      match option_type with
      | Call -> call_price
      | Put -> call_price -. spot +. strike *. df
    in
    if Float.is_nan option_price || Float.(option_price < 0.0)
    then None
    else Some option_price

(** Price a European option using the Lewis (2001) single-strike formula.

    C = S - (sqrt(S*K) * exp(-r*T) / pi) * integral_0^inf
        Re[exp(-i*u*ln(K/S)) * phi(u - i/2) / (u^2 + 1/4)] du

    Evaluated via 32-node Gauss-Laguerre quadrature.
    For tte > 2.0, delegates to [price_kj] to avoid branch-cut issues.
    Returns [None] if result is negative or NaN. *)
let price (p : params) ~(spot : float) ~(strike : float) ~(tte : float)
    ~(rate : float) ~(option_type : Sibyl_contract.Instrument.option_type)
  : float option
  =
  if Float.(tte <= 0.0) || Float.(spot <= 0.0) || Float.(strike <= 0.0)
  then None
  else if Float.(tte > 2.0)
  then price_kj p ~spot ~strike ~tte ~rate ~option_type
  else
    let log_ks = Float.log (strike /. spot) in
    let df = Float.exp (Float.neg rate *. tte) in
    (* Gauss-Laguerre computes: ∫₀∞ f(x)e^{-x} dx ≈ Σ wᵢ f(xᵢ)
       Lewis integral has no exp(-x) factor, so compensate: multiply by exp(xᵢ).
       This works because |phi(u)| decays exponentially for large u. *)
    let integral = ref 0.0 in
    for i = 0 to 31 do
      let u_val = gl_nodes.(i) in
      if Float.(gl_weights.(i) > 0.0) then begin
        (* phi(u - i/2) *)
        let u_shifted = C.{ re = u_val; im = -0.5 } in
        let phi = char_fn p ~r:rate ~tau:tte u_shifted in
        (* exp(-i*u*ln(K/S)) *)
        let exponent = C.mul C.{ re = 0.0; im = Float.neg u_val } (c_of_float log_ks) in
        let phase = C.exp exponent in
        (* u^2 + 1/4 *)
        let denom = u_val *. u_val +. 0.25 in
        let integrand = C.div (C.mul phase phi) (c_of_float denom) in
        (* exp(u_val) compensates for Gauss-Laguerre's built-in exp(-u) *)
        integral := !integral +. (integrand.re *. gl_weights.(i) *. Float.exp u_val)
      end
    done;
    (* Lewis (2001) prefactor: √(S·K)·e^{-rT}/π, not K·e^{-rT}/π *)
    let call_price = spot -. (Float.sqrt (spot *. strike) *. df /. Float.pi) *. !integral in
    let option_price =
      match option_type with
      | Call -> call_price
      | Put -> call_price -. spot +. strike *. df  (* put-call parity *)
    in
    if Float.is_nan option_price || Float.(option_price < 0.0)
    then None
    else Some option_price

(** Extract BS implied vol from Heston model price.

    Computes the Heston call price, then inverts via Black_scholes.implied_vol
    (Newton-Raphson on vega).  Returns [None] if price or IV extraction fails. *)
let implied_vol (p : params) ~(f : float) ~(k : float) ~(tte : float)
    ~(rate : float) : float option
  =
  if Float.(tte <= 0.0) || Float.(f <= 0.0) || Float.(k <= 0.0)
  then None
  else
    (* Compute spot from forward: S = F * exp(-r*T) *)
    let spot = f *. Float.exp (Float.neg rate *. tte) in
    match price p ~spot ~strike:k ~tte ~rate
            ~option_type:Sibyl_contract.Instrument.Call with
    | None -> None
    | Some call_price ->
      Black_scholes.implied_vol ~spot ~strike:k ~tte ~rate
        ~option_type:Sibyl_contract.Instrument.Call
        ~market_price:call_price ()

(** Calibrate Heston params from market vol observations via Nelder-Mead.

    Requires >= 5 points (5 parameters).  Fits {v0, kappa, theta, sigma, rho}
    by minimizing sum of squared IV residuals with parameter transforms
    (abs for positivity, tanh for correlation bounds) and a Feller
    condition penalty.

    Returns [None] if too few points, calibration diverges, or
    residual MSE > 0.01. *)
let calibrate (points : Vol_surface.vol_point list) ~(spot : float)
    ~(rate : float) : params option
  =
  if List.length points < 5 then None
  else
    let points_arr = Array.of_list points in
    let n = Array.length points_arr in
    let n_f = Float.of_int n in
    (* ATM vol as initial variance guess *)
    let atm_vol =
      let sum = Array.fold points_arr ~init:0.0 ~f:(fun acc p -> acc +. p.iv) in
      sum /. n_f
    in
    let atm_var = atm_vol *. atm_vol in
    let x0 = [| atm_var; 2.0; atm_var; 0.5; -0.3 |] in
    let objective x =
      (* Apply transforms to enforce constraints *)
      let v0 = Float.abs x.(0) in
      let kappa = Float.abs x.(1) in
      let theta = Float.abs x.(2) in
      let sigma = Float.abs x.(3) in
      let rho = Float.tanh x.(4) in
      let p = { v0; kappa; theta; sigma; rho } in
      (* Feller penalty: 2*kappa*theta >= sigma^2 for variance to stay positive *)
      let feller_gap = sigma *. sigma -. 2.0 *. kappa *. theta in
      let feller_penalty =
        if Float.(feller_gap > 0.0)
        then 100.0 *. feller_gap *. feller_gap
        else 0.0
      in
      let mse = ref 0.0 in
      for i = 0 to n - 1 do
        let pt = points_arr.(i) in
        let fwd = spot *. Float.exp (rate *. pt.tte_years) in
        match implied_vol p ~f:fwd ~k:pt.strike ~tte:pt.tte_years ~rate with
        | Some model_iv ->
          let diff = model_iv -. pt.iv in
          mse := !mse +. (diff *. diff)
        | None ->
          mse := !mse +. 1.0  (* large penalty for degenerate *)
      done;
      !mse /. n_f +. feller_penalty
    in
    let result = Math_utils.minimize ~f:objective ~x0 ~max_iter:2000 ~tol:1e-6 () in
    let p =
      { v0 = Float.abs result.(0)
      ; kappa = Float.abs result.(1)
      ; theta = Float.abs result.(2)
      ; sigma = Float.abs result.(3)
      ; rho = Float.tanh result.(4)
      }
    in
    let residual = objective result in
    (* Phase 2: Rho pinning — if |rho| > 0.95, pin at ±0.90 and re-optimize *)
    let p, residual =
      if Float.(Float.abs p.rho > 0.95) then begin
        let pinned_rho = if Float.(p.rho > 0.0) then 0.90 else -0.90 in
        let x0_pinned = [| p.v0; p.kappa; p.theta; p.sigma |] in
        let objective_pinned x =
          let v0 = Float.abs x.(0) in
          let kappa = Float.abs x.(1) in
          let theta = Float.abs x.(2) in
          let sigma = Float.abs x.(3) in
          let pp = { v0; kappa; theta; sigma; rho = pinned_rho } in
          let feller_gap = sigma *. sigma -. 2.0 *. kappa *. theta in
          let feller_penalty =
            if Float.(feller_gap > 0.0) then 100.0 *. feller_gap *. feller_gap else 0.0
          in
          let mse = ref 0.0 in
          for i = 0 to n - 1 do
            let pt = points_arr.(i) in
            let fwd = spot *. Float.exp (rate *. pt.tte_years) in
            match implied_vol pp ~f:fwd ~k:pt.strike ~tte:pt.tte_years ~rate with
            | Some model_iv ->
              let diff = model_iv -. pt.iv in
              mse := !mse +. (diff *. diff)
            | None -> mse := !mse +. 1.0
          done;
          !mse /. n_f +. feller_penalty
        in
        let result_pinned = Math_utils.minimize ~f:objective_pinned ~x0:x0_pinned ~max_iter:2000 ~tol:1e-6 () in
        let pp =
          { v0 = Float.abs result_pinned.(0)
          ; kappa = Float.abs result_pinned.(1)
          ; theta = Float.abs result_pinned.(2)
          ; sigma = Float.abs result_pinned.(3)
          ; rho = pinned_rho
          }
        in
        (pp, objective_pinned result_pinned)
      end else
        (p, residual)
    in
    if Float.(p.v0 <= 0.0) || Float.(p.kappa <= 0.0) || Float.(p.theta <= 0.0)
       || Float.(p.sigma <= 0.0) || Float.(Float.abs p.rho >= 1.0)
       || Float.(residual > 0.01)
    then None
    else Some p
