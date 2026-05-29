(** Bates (1996) stochastic-volatility-with-jumps model.

    Composition of Heston (1993) stochastic variance and Merton (1976)
    log-normal Poisson jumps on the price process.  Used as the
    intermediate stop between pure Heston and full Rough Heston for the
    Festina ``stress_headroom`` source (O4): jumps capture the left-tail
    risk that diffusion-only SV misses, without requiring the months of
    work for a full rough-vol tail simulator.

    The Bates characteristic function in log-spot space factors as

      phi_Bates(u) = phi_Heston(u; r - λ·k) * phi_J(u)

    where the jump CF is the standard Merton form

      phi_J(u) = exp( λ·τ·( exp(i·u·μ_J - 0.5·u²·σ_J²) - 1 ) )

    and k = exp(μ_J + 0.5·σ_J²) - 1 is the jump-compensator drift
    adjustment that keeps the discounted price process a martingale.

    Reuses [Heston.char_fn] with the jump-adjusted rate so we get the
    Albrecher et al. (2007) "little Heston trap" stability for free,
    then multiplies by the jump CF.  Pricing uses the same Lewis (2001)
    single-strike Fourier integral with 32-node Gauss-Laguerre quadrature
    that Heston uses — same integrator, same weights, just a different
    characteristic function.

    Three core operations for Phase 2:
    1. [char_fn]     — Bates CF (composed)
    2. [price]       — option price via Lewis/GL
    3. [implied_vol] — Bates price → BS-equivalent IV inversion

    [calibrate] and [simulate_tail_loss] arrive in Phase 3. *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

module C = Stdlib.Complex

(** Jump component of Bates (lognormal jump amplitudes). *)
type jump_params =
  { intensity : float (** λ: expected jumps per year, ≥ 0 *)
  ; mean      : float (** μ_J: mean log-jump size (≈ -0.10 = -10% crash) *)
  ; vol_jump  : float (** σ_J: jump-size standard deviation, > 0 *)
  }
[@@deriving compare, sexp, yojson]

(** Bates params = Heston SV + Merton jumps. *)
type params =
  { heston : Heston.params
  ; jump   : jump_params
  }
[@@deriving compare, sexp, yojson]

let c_of_float r = C.{ re = r; im = 0.0 }
let c_i = C.i

(** Mean jump amplitude minus one: k = E[J] - 1 = exp(μ + σ²/2) - 1.

    Used both for the drift compensator (r → r - λ·k inside Heston) and
    appears in the option-price-series formulation as the "(1+k)^n"
    factor.  Centralized here so the drift logic stays consistent. *)
let jump_compensator (j : jump_params) : float =
  Float.exp (j.mean +. 0.5 *. j.vol_jump *. j.vol_jump) -. 1.0

(** Jump component of the characteristic function in log-spot space.

    phi_J(u) = exp( λ·τ·( exp(i·u·μ_J - 0.5·u²·σ_J²) - 1 ) )

    For λ = 0 this collapses to exp(0) = 1, so multiplying by phi_J
    becomes a no-op and Bates degenerates to Heston (verified in the
    test suite). *)
let jump_char_fn (j : jump_params) ~(tau : float) (u : C.t) : C.t =
  let open C in
  if Float.(j.intensity <= 0.0)
  then c_of_float 1.0
  else begin
    (* i·u·μ_J - 0.5·u²·σ_J² *)
    let mu_term = mul (c_of_float j.mean) (mul c_i u) in
    let sigma2 = c_of_float (j.vol_jump *. j.vol_jump) in
    let u2 = mul u u in
    let var_term = mul (c_of_float 0.5) (mul sigma2 u2) in
    let inner = sub mu_term var_term in
    (* exp(λ·τ·(exp(inner) - 1)) *)
    let bracket = sub (exp inner) (c_of_float 1.0) in
    let exponent = mul (c_of_float (j.intensity *. tau)) bracket in
    exp exponent
  end

(** Bates characteristic function.

    Composes the Heston CF (re-rated by the jump compensator so the
    discounted price stays a martingale) with the Merton jump CF.
    Branch-cut stability inherited from [Heston.char_fn]. *)
let char_fn (p : params) ~(r : float) ~(tau : float) (u : C.t) : C.t =
  let k = jump_compensator p.jump in
  let r_adj = r -. (p.jump.intensity *. k) in
  let phi_h = Heston.char_fn p.heston ~r:r_adj ~tau u in
  let phi_j = jump_char_fn p.jump ~tau u in
  C.mul phi_h phi_j

(* ── Gauss-Laguerre quadrature — shared with [Heston.price] ──
   We re-use Heston's node/weight tables via a small inline duplicate
   here to keep [Bates] independent of any future refactor that might
   move Heston's quadrature private.  The values are identical; if a
   shared utility lands later, both modules can switch to it. *)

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

(** Price a European option under Bates via the Lewis (2001) single-strike
    Fourier formula.

    C = S - (sqrt(S·K)·e^{-rT}/π) · ∫_0^∞ Re[ e^{-i·u·ln(K/S)} · phi(u - i/2) / (u² + 1/4) ] du

    Returns [None] for degenerate inputs or if the integral produces a
    negative/NaN price.  Mirrors [Heston.price] one-to-one — the only
    difference is the CF source (Bates vs Heston). *)
let price (p : params) ~(spot : float) ~(strike : float) ~(tte : float)
    ~(rate : float) ~(option_type : Sibyl_contract.Instrument.option_type)
  : float option
  =
  if Float.(tte <= 0.0) || Float.(spot <= 0.0) || Float.(strike <= 0.0)
     || Float.(p.jump.intensity < 0.0) || Float.(p.jump.vol_jump < 0.0)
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
        let exponent = C.mul C.{ re = 0.0; im = Float.neg u_val } (c_of_float log_ks) in
        let phase = C.exp exponent in
        let denom = u_val *. u_val +. 0.25 in
        let integrand = C.div (C.mul phase phi) (c_of_float denom) in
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

(** Extract BS implied vol from a Bates model price.

    Computes the Bates call price, then inverts via [Black_scholes.implied_vol]
    (Newton-Raphson on vega).  This is the "Bates IV" — the BS-equivalent
    vol that prices the same call as Bates.  Returns [None] if the Bates
    price is degenerate or BS inversion fails. *)
let implied_vol (p : params) ~(f : float) ~(k : float) ~(tte : float)
    ~(rate : float) : float option
  =
  if Float.(tte <= 0.0) || Float.(f <= 0.0) || Float.(k <= 0.0)
  then None
  else
    let spot = f *. Float.exp (Float.neg rate *. tte) in
    match price p ~spot ~strike:k ~tte ~rate
            ~option_type:Sibyl_contract.Instrument.Call with
    | None -> None
    | Some call_price ->
      Black_scholes.implied_vol ~spot ~strike:k ~tte ~rate
        ~option_type:Sibyl_contract.Instrument.Call
        ~market_price:call_price ()

(** Convenience: build a Bates from a calibrated Heston by attaching
    default jump params (λ=1.0/yr, μ_J=-10%, σ_J=20%).  Used as the
    8-dim Nelder-Mead seed inside [calibrate]. *)
let of_heston (h : Heston.params) : params =
  { heston = h
  ; jump = { intensity = 1.0; mean = -0.10; vol_jump = 0.20 }
  }

(* ── Calibration ────────────────────────────────
   Two-stage Nelder-Mead: warm-start Heston (5 params) via
   [Heston.calibrate], then extend the search space to 8 dimensions
   with the three jump parameters.  The warm-start is critical — a
   cold-start 8-dim search on the same Lewis/GL pricer routinely fails
   to recover synthetic jump params because the SV/jump degeneracy at
   a single tenor is too easy to fall into.

   Parameter encoding:
   - x[0..4] are the Heston dims, transformed identically to
     [Heston.calibrate] (abs for v0/kappa/theta/sigma, tanh for rho).
   - x[5] is jump intensity λ ≥ 0 (abs transform).
   - x[6] is jump mean μ_J (identity — can be negative; defaults to
     -0.10).
   - x[7] is jump vol σ_J ≥ 0 (abs transform). *)

let _params_of_x (x : float array) ~(rho_pinned : float option) : params =
  let h_rho =
    match rho_pinned with
    | Some r -> r
    | None -> Float.tanh x.(4)
  in
  let heston : Heston.params =
    { v0    = Float.abs x.(0)
    ; kappa = Float.abs x.(1)
    ; theta = Float.abs x.(2)
    ; sigma = Float.abs x.(3)
    ; rho   = h_rho
    }
  in
  let jump : jump_params =
    { intensity = Float.abs x.(5)
    ; mean      = x.(6)
    ; vol_jump  = Float.abs x.(7)
    }
  in
  { heston; jump }

let _objective (x : float array) ~(points : Vol_surface.vol_point array)
    ~(spot : float) ~(rate : float) ~(rho_pinned : float option)
  : float
  =
  let p = _params_of_x x ~rho_pinned in
  let n = Array.length points in
  let n_f = Float.of_int n in
  let mse = ref 0.0 in
  for i = 0 to n - 1 do
    let pt = points.(i) in
    let fwd = spot *. Float.exp (rate *. pt.tte_years) in
    match implied_vol p ~f:fwd ~k:pt.strike ~tte:pt.tte_years ~rate with
    | Some model_iv ->
      let diff = model_iv -. pt.iv in
      mse := !mse +. (diff *. diff)
    | None ->
      mse := !mse +. 1.0
  done;
  (* Feller penalty on the Heston block, identical magnitude to
     [Heston.calibrate]. *)
  let feller_gap =
    p.heston.sigma *. p.heston.sigma -. 2.0 *. p.heston.kappa *. p.heston.theta
  in
  let feller_penalty =
    if Float.(feller_gap > 0.0)
    then 100.0 *. feller_gap *. feller_gap
    else 0.0
  in
  (* Soft penalty: keep jump intensity bounded — empirically λ > 20
     produces degenerate prices.  Soft, not a hard reject, so the
     minimizer can still leave that region cleanly. *)
  let lambda_penalty =
    if Float.(p.jump.intensity > 20.0)
    then 10.0 *. (p.jump.intensity -. 20.0) ** 2.0
    else 0.0
  in
  (!mse /. n_f) +. feller_penalty +. lambda_penalty

(** Calibrate Bates params from market vol observations via two-stage
    Nelder-Mead.

    Requires >= 8 points (8 parameters).  Calls [Heston.calibrate] for
    a 5-param warm-start, then attaches default jump params and runs
    Nelder-Mead in 8 dimensions.

    Returns [None] when:
    - Fewer than 8 vol points provided
    - Heston warm-start fails ([Heston.calibrate] returns None)
    - Final residual MSE > 0.01
    - Any final parameter is out of physical bounds *)
let calibrate (points : Vol_surface.vol_point list) ~(spot : float)
    ~(rate : float) : params option
  =
  if List.length points < 8 then None
  else
    match Heston.calibrate points ~spot ~rate with
    | None -> None
    | Some h_warm ->
      let points_arr = Array.of_list points in
      (* Encode warm-start: invert the abs/tanh transforms by feeding
         the positive values directly and atanh-rho into x.(4). *)
      let atanh r =
        (* Clip rho into the open interval (-1, 1) for numerical
           stability before atanh.  Heston.calibrate already enforces
           |rho| < 1, so this is a safety belt. *)
        let r' = Float.max (-0.999_999) (Float.min 0.999_999 r) in
        0.5 *. Float.log ((1.0 +. r') /. (1.0 -. r'))
      in
      let x0 =
        [| h_warm.v0
         ; h_warm.kappa
         ; h_warm.theta
         ; h_warm.sigma
         ; atanh h_warm.rho
         ; 1.0    (* λ default *)
         ; -0.10  (* μ_J default *)
         ; 0.20   (* σ_J default *)
        |]
      in
      let f = _objective ~points:points_arr ~spot ~rate ~rho_pinned:None in
      let result = Math_utils.minimize ~f ~x0 ~max_iter:3000 ~tol:1e-6 () in
      let p = _params_of_x result ~rho_pinned:None in
      let residual = f result in
      (* If rho saturates near ±1, pin it and re-optimize the other 7
         params, matching the Heston.calibrate post-processing. *)
      let p, residual =
        if Float.(Float.abs p.heston.rho > 0.95) then begin
          let pinned_rho = if Float.(p.heston.rho > 0.0) then 0.90 else -0.90 in
          let x0_pinned =
            [| p.heston.v0
             ; p.heston.kappa
             ; p.heston.theta
             ; p.heston.sigma
             ; 0.0  (* unused when rho_pinned = Some _ *)
             ; p.jump.intensity
             ; p.jump.mean
             ; p.jump.vol_jump
            |]
          in
          let f_p =
            _objective ~points:points_arr ~spot ~rate
              ~rho_pinned:(Some pinned_rho)
          in
          let result_p =
            Math_utils.minimize ~f:f_p ~x0:x0_pinned ~max_iter:2000 ~tol:1e-6 ()
          in
          let pp = _params_of_x result_p ~rho_pinned:(Some pinned_rho) in
          (pp, f_p result_p)
        end else
          (p, residual)
      in
      (* Physical-plausibility bounds (added 2026-05-27 after
         production audit found tail_headroom values of -44 / -69 on
         BKR / HCA / CDW driven by calibrations with no upper bound
         on sigma / theta / v0 / vol_jump. Equity-vol ANNUALIZED is
         bounded by ~3.0 (300% vol) even during crashes; variance
         (vol^2) by ~9.0. Anything fitting above is producing
         degenerate MC paths, not modeling reality. The Feller
         condition 2*k*t >= sigma^2 is required for variance to stay
         strictly positive in continuous time — violation lets the
         Andersen full-truncation simulator integrate to large
         negative variance which floors to 0 and back to nonsense,
         masking calibration failure. *)
      let h = p.heston in
      let feller_ok = Float.(2.0 *. h.kappa *. h.theta >= h.sigma *. h.sigma) in
      if Float.(p.heston.v0 <= 0.0)
         || Float.(p.heston.kappa <= 0.0)
         || Float.(p.heston.theta <= 0.0)
         || Float.(p.heston.sigma <= 0.0)
         || Float.(Float.abs p.heston.rho >= 1.0)
         || Float.(p.jump.intensity < 0.0)
         || Float.(p.jump.vol_jump < 0.0)
         || Float.(residual > 0.01)
         || Float.(p.heston.v0 > 9.0)
         || Float.(p.heston.theta > 9.0)
         || Float.(p.heston.sigma > 4.0)
         || Float.(p.jump.vol_jump > 3.0)
         || not feller_ok
      then None
      else Some p

(* ── Monte Carlo tail simulator ─────────────────
   Andersen (2006) full-truncation Euler-Milstein for the Heston
   variance leg, with per-step Poisson jumps drawn directly from
   stdlib Random.  Antithetic pairs halve the variance vs naive paths.
   Returns the q-th quantile of the simulated terminal log-return —
   the "current" tail to compare against the realized_tail baseline. *)

let _box_muller (state : Random.State.t) : float * float =
  let u1 = ref (Random.State.float state 1.0) in
  while Float.(!u1 < 1e-30) do
    u1 := Random.State.float state 1.0
  done;
  let u2 = Random.State.float state 1.0 in
  let r = Float.sqrt (-2.0 *. Float.log !u1) in
  let theta = 2.0 *. Float.pi *. u2 in
  (r *. Float.cos theta, r *. Float.sin theta)

(** Sample one Poisson(rate) draw via Knuth's algorithm.

    rate is the per-interval mean (λ·dt for our sub-step usage), which is
    very small (≈ 4e-4 for λ=1/yr, dt=1d/10).  Knuth's algorithm
    terminates almost surely after 0–1 iterations in that regime, so this
    is effectively O(1).  For rate > ~30 a different algorithm (e.g.
    rejection) would be better, but Bates calibration practically pins
    intensity inside [0, 20] so we never reach that range. *)
let _poisson (state : Random.State.t) ~(rate : float) : int =
  if Float.(rate <= 0.0)
  then 0
  else begin
    let l = Float.exp (Float.neg rate) in
    let k = ref 0 in
    let prod = ref (Random.State.float state 1.0) in
    while Float.(!prod > l) do
      Stdlib.incr k;
      prod := !prod *. Random.State.float state 1.0
    done;
    !k
  end

(** Simulate one Bates log-return path over [tte] years using
    [n_steps] sub-steps.  Uses Andersen full-truncation for variance
    and adds Poisson-driven log-normal jumps per step.

    Returns the terminal log-return ln(S_T / S_0) — the natural unit
    for comparing against the daily-log-return baseline from
    [realized_tail.json]. *)
let _simulate_log_return (p : params) ~(rate : float) ~(tte : float)
    ~(n_steps : int) ~(state : Random.State.t) : float
  =
  let dt = tte /. Float.of_int n_steps in
  let sqrt_dt = Float.sqrt dt in
  let h = p.heston in
  let j = p.jump in
  let k = jump_compensator j in
  let r_adj = rate -. (j.intensity *. k) in
  let v = ref h.v0 in
  let log_s = ref 0.0 in
  let rho_term = h.rho in
  let rho_compl = Float.sqrt (Float.max 0.0 (1.0 -. (rho_term *. rho_term))) in
  for _ = 1 to n_steps do
    let z1, z2_raw = _box_muller state in
    let z2 = (rho_term *. z1) +. (rho_compl *. z2_raw) in
    let v_pos = Float.max !v 0.0 in
    let sqrt_v = Float.sqrt v_pos in
    (* Diffusive log-return increment *)
    let drift_diff = (r_adj -. (0.5 *. v_pos)) *. dt in
    let diffusion = sqrt_v *. sqrt_dt *. z1 in
    log_s := !log_s +. drift_diff +. diffusion;
    (* Jump increment: # of jumps in this sub-step is Poisson(λ·dt).
       Each jump shifts log-spot by a Normal(μ_J, σ_J²) draw. *)
    let n_jumps = _poisson state ~rate:(j.intensity *. dt) in
    if n_jumps > 0 then begin
      for _ = 1 to n_jumps do
        let jz, _ = _box_muller state in
        log_s := !log_s +. j.mean +. (j.vol_jump *. jz)
      done
    end;
    (* Variance update — Andersen full truncation *)
    v := !v +. (h.kappa *. (h.theta -. !v) *. dt)
         +. (h.sigma *. sqrt_v *. sqrt_dt *. z2);
    v := Float.max !v 0.0
  done;
  !log_s

(** [simulate_tail_loss p ~rate ~tte ~quantile ~n_paths ~n_steps ~seed]
    runs a Bates Monte Carlo at the requested horizon and returns the
    empirical q-th quantile of terminal log-returns.

    Defaults:
    - [n_paths]  = 10 000  (independent draws; see note in body)
    - [n_steps]  = 10      (10 sub-steps per [tte], i.e. 24-min for a
                           1-day horizon — sufficient for Euler-Milstein
                           stability at typical equity κ values)
    - [quantile] = 0.01    (1% tail)
    - [seed]     = None    (None → fresh state from system entropy)

    Returns [None] if [n_paths <= 0] or [n_steps <= 0]. *)
let simulate_tail_loss (p : params) ~(rate : float) ~(tte : float)
    ?(quantile = 0.01) ?(n_paths = 10_000) ?(n_steps = 10)
    ?(seed : int option = None) ()
  : float option
  =
  if n_paths <= 0 || n_steps <= 0 || Float.(tte <= 0.0)
     || Float.(quantile <= 0.0) || Float.(quantile >= 1.0)
  then None
  else begin
    let state =
      match seed with
      | Some s -> Random.State.make [| s |]
      | None -> Random.State.make_self_init ()
    in
    (* True antithetic sampling for Bates jumps is awkward (the Poisson
       count breaks reflection symmetry), so we use independent draws
       and rely on n_paths to control standard error.  Variance
       reduction can be revisited in a follow-up if MC noise is
       observed in the daily stress_headroom signal — moments-matching
       or stratified sampling are the natural next moves. *)
    let returns = Array.create ~len:n_paths 0.0 in
    for i = 0 to n_paths - 1 do
      returns.(i) <- _simulate_log_return p ~rate ~tte ~n_steps ~state
    done;
    let total = n_paths in
    (* Sort returns ascending, then linear-interpolated quantile —
       matches the Python realized_tail_service.py quantile semantics. *)
    Array.sort returns ~compare:Float.compare;
    let n = total in
    let pos = quantile *. Float.of_int (n - 1) in
    let lo = Int.of_float (Float.round_down pos) in
    let hi = Int.of_float (Float.round_up pos) in
    let raw =
      if lo = hi
      then returns.(lo)
      else begin
        let frac = pos -. Float.of_int lo in
        (returns.(lo) *. (1.0 -. frac)) +. (returns.(hi) *. frac)
      end
    in
    (* Defense-in-depth: a 1-day log-return below -1.0 implies a
       63%+ single-day drop at the q-th quantile, which has never
       happened in any equity index in modern history. Such a value
       is a sign of MC pathology, not a real tail estimate. Return
       None so the writer falls back to the SVI-wing proxy. Added
       2026-05-27 alongside the calibrator parameter bounds. *)
    if Float.(raw < -1.0) || Float.is_nan raw || Float.is_inf raw
    then None
    else Some raw
  end
