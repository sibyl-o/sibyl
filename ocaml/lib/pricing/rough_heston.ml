(** Rough Heston stochastic volatility model (El Euch & Rosenbaum 2019).

    Extends classical Heston by replacing the exponential mean-reversion kernel
    with a fractional kernel controlled by Hurst exponent H in (0, 0.5).
    When H = 0.5, the model degenerates to classical Heston.

    The characteristic function retains exponential-affine form:
      phi(u) = exp(C(u,T) + I^(1-alpha)D(u,T) * v0)
    but D now satisfies a fractional Riccati equation (Volterra integral
    equation of the second kind), solved via implicit product integration.

    Four core operations:
    1. [price]       — Rough Heston option price via Lewis (2001) + GL quadrature
    2. [implied_vol] — Rough Heston price -> BS implied vol inversion
    3. [calibrate]   — fit 6 params from market vol observations
    4. [solve_fractional_riccati] — implicit product-integration scheme for the Volterra equation *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

module C = Stdlib.Complex

(** Rough Heston parameters (El Euch & Rosenbaum 2019). *)
type params =
  { v0    : float   (** Initial variance, > 0 *)
  ; kappa : float   (** Mean-reversion speed, > 0 *)
  ; theta : float   (** Long-run variance, > 0 *)
  ; sigma : float   (** Vol of vol, > 0 *)
  ; rho   : float   (** Spot-vol correlation, -1 < rho < 1 *)
  ; h     : float   (** Hurst exponent, 0 < h < 0.5 *)
  }
[@@deriving compare, sexp, yojson]

(* ── Complex helpers ──────────────────────────── *)

let c_of_float r = C.{ re = r; im = 0.0 }
let c_i = C.i

(* ── Fractional Riccati via implicit product integration ──

   D(t) = (1/Gamma(alpha)) * integral_0^t (t-s)^(alpha-1) * F(D(s)) ds

   where alpha = H + 0.5 and F(x) = -0.5*(u^2 + i*u) + (rho*sigma*i*u - kappa)*x + 0.5*sigma^2*x^2

   Discretised on uniform grid t_j = j*dt, j = 0..N with D(0) = 0.

   Rectangle product-integration weights:
     w(k) = ((k+1)^alpha - k^alpha) * dt^alpha / Gamma(alpha+1).
   At t_n, replace the final left-endpoint term by the implicit endpoint:
     D_n = sum_{j=0}^{n-1} w(n-j-1) F(D_j)
           + w(0) (F(D_n) - F(D_{n-1})).
   Solve the resulting complex quadratic using its root continuous at dt=0.
   This is a first-order endpoint scheme, not the Adams trapezoidal rule. *)

(** Evaluate the Riccati RHS: F(x) = -0.5*(u^2 + i*u) + (rho*sigma*i*u - kappa)*x + 0.5*sigma^2*x^2

    The constant term is negative: from collecting V-dependent terms in the
    characteristic function exponent, -V/2 from the stock drift and
    (iu)^2 V/2 = -u^2 V/2 from the quadratic variation give
    c0 = -(u^2 + iu)/2.  *)
let riccati_rhs ~(u : C.t) ~(kappa : float) ~(sigma : float) ~(rho : float)
    (x : C.t) : C.t =
  let open C in
  (* constant term: -0.5 * (u^2 + i*u) *)
  let u2 = mul u u in
  let iu = mul c_i u in
  let c0 = mul (c_of_float (-0.5)) (add u2 iu) in
  (* linear term: (rho*sigma*i*u - kappa) * x *)
  let lin_coeff = sub (mul (c_of_float (rho *. sigma)) iu) (c_of_float kappa) in
  let c1 = mul lin_coeff x in
  (* quadratic term: 0.5 * sigma^2 * x^2 *)
  let c2 = mul (c_of_float (0.5 *. sigma *. sigma)) (mul x x) in
  add (add c0 c1) c2

(** Solve the fractional Riccati equation via implicit product integration.
    Returns D(t) at each grid point t_j = j*dt for j = 0..n_steps. *)
let solve_fractional_riccati (p : params) ~(u : C.t) ~(tau : float) ~(n_steps : int)
  : C.t array =
  let alpha = p.h +. 0.5 in
  let dt = tau /. Float.of_int n_steps in
  let gamma_a1 = Math_utils.gamma (alpha +. 1.0) in
  let dt_alpha = dt ** alpha in
  let bn = dt_alpha /. gamma_a1 in
  let f = riccati_rhs ~u ~kappa:p.kappa ~sigma:p.sigma ~rho:p.rho in
  (* D array and F(D) cache *)
  let d = Array.create ~len:(n_steps + 1) C.zero in
  let fd = Array.create ~len:(n_steps + 1) C.zero in
  (* D(0) = 0, F(D(0)) = F(0) *)
  fd.(0) <- f C.zero;
  (* Precompute weight function: w(k) = ((k+1)^alpha - k^alpha) for k >= 0 *)
  let w k =
    let kf = Float.of_int k in
    ((kf +. 1.0) ** alpha -. kf ** alpha) *. dt_alpha /. gamma_a1
  in
  for n = 1 to n_steps do
    (* Accumulate rectangle-rule sum over j = 0..n-1:
       sum = Σ w(n-j-1) * F(D_j)
       where w(n-j-1) is the kernel weight for interval [t_j, t_{j+1}].
       Note: w(0) = bn, so F(D_{n-1}) is already in the sum. *)
    let sum = ref C.zero in
    for j = 0 to n - 1 do
      let a_nj = w (n - j - 1) in
      sum := C.add !sum (C.mul (c_of_float a_nj) fd.(j))
    done;
    (* Implicit endpoint correction. Solve D = constant + bn*F(D)
       exactly as a complex quadratic; select the root continuous at bn=0.
       The old explicit endpoint evaluation explodes at high Fourier nodes. *)
    let constant = C.sub !sum (C.mul (c_of_float bn) fd.(n - 1)) in
    let c0 = f C.zero in
    let rhs = C.add constant (C.mul (c_of_float bn) c0) in
    let lin = C.sub (C.mul (c_of_float (p.rho *. p.sigma)) (C.mul c_i u))
                   (c_of_float p.kappa) in
    let b = C.sub (c_of_float 1.0) (C.mul (c_of_float bn) lin) in
    let a = 0.5 *. bn *. p.sigma *. p.sigma in
    let discriminant = C.sub (C.mul b b) (C.mul (c_of_float (4.0 *. a)) rhs) in
    let d_corr =
      if Float.(C.norm c0 = 0.0) then C.zero (* u=0 or -i: exact zero solution *)
      else C.div (C.mul (c_of_float 2.0) rhs) (C.add b (C.sqrt discriminant)) in
    d.(n) <- d_corr;
    fd.(n) <- f d_corr
  done;
  d

(** Characteristic function of the Rough Heston model.

    phi(u) = exp(C(u,T) + I^(1-alpha)D(u,T) * v0)

    where D is the fractional Riccati solution and
    C = r*i*u*T + kappa*theta * integral_0^T D(s) ds

    The D function satisfies a fractional Riccati equation (Volterra integral
    equation), but the C coefficient uses an *ordinary* integral of D —
    see Callegaro, Grasselli & Pages (2019, eq. 6) and
    Gatheral & Radoičić (2019, eq. 2.4).

    Uses trapezoidal rule with the same grid as D. *)
let char_fn (p : params) ~(r : float) ~(tau : float) ?(n_steps = 200)
    (u : C.t) : C.t =
  let open C in
  let d_arr = solve_fractional_riccati p ~u ~tau ~n_steps in
  (* El Euch & Rosenbaum: v0 multiplies I^(1-alpha) D, not D(T).
     D = I^alpha F(D), hence I^(1-alpha)D = integral F(D) ds. *)
  let initial_variance_integral = ref zero in
  (* Compute C coefficient:
     C = r*i*u*T + kappa*theta * integral_0^T D(s) ds

     Use trapezoidal rule on the uniform grid t_j = j*dt. *)
  let dt = tau /. Float.of_int n_steps in
  let integral = ref zero in
  for j = 0 to n_steps - 1 do
    (* Trapezoidal: average of D(j) and D(j+1) *)
    let avg = mul (c_of_float 0.5) (add d_arr.(j) d_arr.(j + 1)) in
    integral := add !integral (mul (c_of_float dt) avg);
    let rhs x = riccati_rhs ~u ~kappa:p.kappa ~sigma:p.sigma ~rho:p.rho x in
    let rhs_avg = mul (c_of_float 0.5) (add (rhs d_arr.(j)) (rhs d_arr.(j + 1))) in
    initial_variance_integral := add !initial_variance_integral (mul (c_of_float dt) rhs_avg)
  done;
  let kt = p.kappa *. p.theta in
  let c_coeff =
    add
      (mul (mul (c_of_float r) (mul c_i u)) (c_of_float tau))
      (mul (c_of_float kt) !integral)
  in
  exp (add c_coeff (mul !initial_variance_integral (c_of_float p.v0)))

(** Price a European option using the Lewis (2001) single-strike formula.

    Same Gauss-Laguerre quadrature as classical Heston, reusing the GL nodes
    and weights from {!Heston}.

    Returns [None] if result is negative or NaN. *)
let price (p : params) ~(spot : float) ~(strike : float) ~(tte : float)
    ~(rate : float) ~(option_type : Sibyl_contract.Instrument.option_type)
    ?(n_steps = 200) ()
  : float option
  =
  Heston.fourier_price ~char_fn:(char_fn p ~r:rate ~tau:tte ~n_steps)
    ~variance:(Float.max p.v0 p.theta *. tte) ~spot ~strike ~tte ~rate ~option_type

(** Extract BS implied vol from Rough Heston model price.

    Computes the Rough Heston call price, then inverts via
    {!Black_scholes.implied_vol}. Returns [None] if price or IV extraction
    fails. *)
let implied_vol (p : params) ~(f : float) ~(k : float) ~(tte : float)
    ~(rate : float) ?(n_steps = 200) () : float option
  =
  if Float.(tte <= 0.0) || Float.(f <= 0.0) || Float.(k <= 0.0)
  then None
  else
    let spot = f *. Float.exp (Float.neg rate *. tte) in
    match price p ~spot ~strike:k ~tte ~rate
            ~option_type:Sibyl_contract.Instrument.Call ~n_steps () with
    | None -> None
    | Some call_price ->
      Black_scholes.implied_vol ~spot ~strike:k ~tte ~rate
        ~option_type:Sibyl_contract.Instrument.Call
        ~market_price:call_price ()

(** Calibrate Rough Heston params from market vol observations via Nelder-Mead.

    Requires >= 6 points (6 parameters).  Fits {v0, kappa, theta, sigma, rho, h}
    with parameter transforms (abs for positivity, tanh for correlation bounds,
    sigmoid for Hurst exponent) and a Feller condition penalty.

    Uses reduced n_steps=64 during calibration for speed.

    Returns [None] if too few points, calibration diverges, or
    residual MSE > 0.01. *)
let calibrate (points : Vol_surface.vol_point list) ~(spot : float)
    ~(rate : float) : params option
  =
  if List.length points < 6 then None
  else
    let points_arr = Array.of_list points in
    let n = Array.length points_arr in
    let n_f = Float.of_int n in
    let atm_vol =
      let sum = Array.fold points_arr ~init:0.0 ~f:(fun acc p -> acc +. p.iv) in
      sum /. n_f
    in
    let atm_var = atm_vol *. atm_vol in
    (* x = [| v0; kappa; theta; sigma; rho; h |] *)
    let x0 = [| atm_var; 2.0; atm_var; 0.5; -0.3; -1.0 |] in
    (* h transform: sigmoid maps -1.0 -> ~0.27, good starting H *)
    let objective x =
      let v0 = Float.abs x.(0) in
      let kappa = Float.abs x.(1) in
      let theta = Float.abs x.(2) in
      let sigma = Float.abs x.(3) in
      let rho = Float.tanh x.(4) in
      (* h = 0.5 * sigmoid(x) enforces 0 < h < 0.5 *)
      let h = 0.5 /. (1.0 +. Float.exp (Float.neg x.(5))) in
      let p = { v0; kappa; theta; sigma; rho; h } in
      (* Feller penalty *)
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
        match implied_vol p ~f:fwd ~k:pt.strike ~tte:pt.tte_years ~rate ~n_steps:64 () with
        | Some model_iv ->
          let diff = model_iv -. pt.iv in
          mse := !mse +. (diff *. diff)
        | None ->
          mse := !mse +. 1.0
      done;
      !mse /. n_f +. feller_penalty
    in
    let result = Math_utils.minimize ~f:objective ~x0 ~max_iter:3000 ~tol:1e-6 () in
    let p =
      { v0 = Float.abs result.(0)
      ; kappa = Float.abs result.(1)
      ; theta = Float.abs result.(2)
      ; sigma = Float.abs result.(3)
      ; rho = Float.tanh result.(4)
      ; h = 0.5 /. (1.0 +. Float.exp (Float.neg result.(5)))
      }
    in
    let residual = objective result in
    if Float.(p.v0 <= 0.0) || Float.(p.kappa <= 0.0) || Float.(p.theta <= 0.0)
       || Float.(p.sigma <= 0.0) || Float.(Float.abs p.rho >= 1.0)
       || Float.(p.h <= 0.0) || Float.(p.h >= 0.5)
       || Float.(residual > 0.01)
    then None
    else Some p
