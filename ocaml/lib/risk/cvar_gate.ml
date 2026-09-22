(** CVaR gate — Layer 5 of the risk hierarchy.

    Estimates tail risk from daily equity returns using Peaks Over Threshold
    with a Generalized Pareto Distribution (GPD). Scales or blocks signals
    when portfolio CVaR exceeds configured thresholds.

    Math:
    1. Collect daily returns, convert to losses = max(0, -return)
    2. Set threshold u = quantile(losses, threshold_quantile)
    3. Fit GPD(shape, scale) to exceedances via method of moments
    4. VaR = u + (scale/shape) * ((n/k * (1-conf))^(-shape) - 1)
    5. CVaR = VaR/(1-shape) + (scale - shape*u)/(1-shape)
    6. cvar_cents = CVaR * equity_cents

    Stateful: accumulates daily returns, refits periodically. *)

open! Core

type config =
  { confidence : float              (** CVaR confidence level. Default 0.95 *)
  ; threshold_quantile : float      (** POT threshold quantile. Default 0.90 *)
  ; min_observations : int          (** Cold start pass-through below this. Default 30 *)
  ; elevated_cvar_cents : int       (** Scale to 0.5x above this. Default 5000 *)
  ; extreme_cvar_cents : int        (** Hard block above this. Default 10000 *)
  ; window_days : int               (** Rolling window size. Default 60 *)
  ; refit_interval : int            (** Refit GPD every N check() calls. Default 50 *)
  ; equity_cents : int              (** Portfolio size for CVaR conversion. Default 100_000 *)
  }
[@@deriving sexp]

let default_config =
  { confidence = 0.95
  ; threshold_quantile = 0.90
  ; min_observations = 30
  ; elevated_cvar_cents = 5000
  ; extreme_cvar_cents = 10000
  ; window_days = 60
  ; refit_interval = 50
  ; equity_cents = 100_000
  }

type check_result =
  { approved : bool
  ; scale : float
  ; reason : string
  ; cvar_cents : int
  }

(** GPD parameters. *)
type gpd_params =
  { shape : float   (** xi: tail heaviness. 0 = exponential, > 0 = heavy tail *)
  ; scale : float   (** sigma: spread *)
  }

type t =
  { config : config
  ; mutable returns : float list    (** Daily returns, most recent first *)
  ; mutable gpd : gpd_params option
  ; mutable threshold : float       (** POT threshold u *)
  ; mutable n_exceedances : int
  ; mutable check_count : int
  ; mutable last_fit_count : int
  }

let create config =
  { config
  ; returns = []
  ; gpd = None
  ; threshold = 0.0
  ; n_exceedances = 0
  ; check_count = 0
  ; last_fit_count = 0
  }

(** Add a daily return observation. *)
let update t ~daily_return =
  t.returns <- daily_return :: t.returns;
  (* Trim to window *)
  if List.length t.returns > t.config.window_days then
    t.returns <- List.take t.returns t.config.window_days

(** Quantile of a sorted array. *)
let quantile (sorted : float array) (q : float) : float =
  let n = Array.length sorted in
  if n = 0 then 0.0
  else
    let idx = Float.of_int (n - 1) *. q in
    let lo = Float.to_int (Float.round_down idx) in
    let hi = Int.min (lo + 1) (n - 1) in
    let frac = idx -. Float.of_int lo in
    sorted.(lo) *. (1.0 -. frac) +. sorted.(hi) *. frac

(** Fit GPD by method of moments: xi = (1 - mean^2 / variance) / 2,
    sigma = mean * (1 - xi). This is not an MLE fit. *)
let fit_gpd (exceedances : float array) : gpd_params option =
  let n = Array.length exceedances in
  if n < 5 then None
  else
    let mean = Array.fold exceedances ~init:0.0 ~f:( +. ) /. Float.of_int n in
    let var =
      Array.fold exceedances ~init:0.0 ~f:(fun acc x ->
        acc +. (x -. mean) *. (x -. mean))
      /. Float.of_int n
    in
    if Float.(var <= 0.0) || Float.(mean <= 0.0) then
      Some { shape = 0.0; scale = mean }
    else
      (* Method of moments for GPD. Derive shape first, CLAMP it, then derive
         scale FROM THE CLAMPED SHAPE — in that order, because the two are not
         independent: the identity this function's docstring states is
         sigma = mean * (1 - xi), so a clamped xi with a scale computed from the
         unclamped one is not a GPD fit, it is two numbers.

         Measured on the previous ordering, which computed
         scale = 0.5 * mean * (mean^2/var + 1) before clamping:

           exceedances                            raw xi     scale     consistent
           [1; 1; 1; 1; 11]                       +0.2188    2.3438    2.3438  (same)
           [1; 2; 3; 4; 5]                        -1.75      8.25      4.5     (1.8x)
           [1; 1; 1; 1; 1.1]                    -324.6     332.14      1.53  (217x)
           [0.02;0.021;0.0205;0.0202;0.0208]   -1544.5      31.684     0.0308 (1030x)
           [0.01;0.01;0.01;0.01;0.0101]       -31374.6     314.38      0.0150 (20917x)

         The clamp is not an edge case here. Exceedances are losses just past a
         high quantile, so they CLUSTER — and the tighter they cluster the lower
         the variance, which is exactly what drives mean^2/var up and the raw xi
         down past -0.5. An inflated scale feeds var_gpd directly, so the gate
         computed a tail loss that could be four orders too large. That errs
         toward blocking rather than trading, which is why it was invisible.

         Where the clamp does NOT bite the two expressions are algebraically the
         same: 1 - xi = 1 - (1 - m^2/v)/2 = (1 + m^2/v)/2, so
         mean * (1 - xi) = 0.5 * mean * (m^2/v + 1). The first row above shows it.

         Note also that the UPPER clamp is unreachable: xi = (1 - m^2/v)/2 and
         m^2/v >= 0, so xi <= 0.5 always and `Float.min 2.0` can never fire. It
         is kept as a total-function guard, not because a fit can reach it. *)
      let shape = 0.5 *. (1.0 -. mean *. mean /. var) in
      let shape = Float.max (-0.5) (Float.min 2.0 shape) in
      let scale = Float.max 1e-10 (mean *. (1.0 -. shape)) in
      Some { shape; scale }

(** Compute VaR at given confidence using fitted GPD. *)
let var_gpd ~(gpd : gpd_params) ~(threshold : float) ~(n_total : int)
    ~(n_exceed : int) ~(confidence : float) : float =
  if n_exceed = 0 || n_total = 0 then 0.0
  else
    let tail_prob = Float.of_int n_total /. Float.of_int n_exceed *. (1.0 -. confidence) in
    if Float.(tail_prob <= 0.0) then threshold
    else if Float.(Float.abs gpd.shape < 1e-10) then
      (* Exponential tail (shape ≈ 0) *)
      threshold +. gpd.scale *. Float.log (1.0 /. tail_prob)
    else
      threshold +. gpd.scale /. gpd.shape
        *. (Float.( ** ) tail_prob (Float.neg gpd.shape) -. 1.0)

(** Compute CVaR (Expected Shortfall) from VaR and GPD params. *)
let cvar_gpd ~(gpd : gpd_params) ~(var : float) ~(threshold : float) : float =
  if Float.(gpd.shape >= 1.0) then
    Float.infinity  (* infinite mean for heavy tail *)
  else
    var /. (1.0 -. gpd.shape)
    +. (gpd.scale -. gpd.shape *. threshold) /. (1.0 -. gpd.shape)

(** Internal: refit GPD from current returns. *)
let refit t =
  let n_returns = List.length t.returns in
  if n_returns < t.config.min_observations then begin
    t.gpd <- None;
    t.threshold <- 0.0;
    t.n_exceedances <- 0
  end else begin
    let losses =
      List.filter_map t.returns ~f:(fun r ->
        if Float.(r < 0.0) then Some (Float.neg r) else None)
    in
    let sorted = Array.of_list losses in
    Array.sort sorted ~compare:Float.compare;
    let n = Array.length sorted in
    if n < 2 then begin
      t.gpd <- None;
      t.threshold <- 0.0;
      t.n_exceedances <- 0
    end else begin
      let u = quantile sorted t.config.threshold_quantile in
      t.threshold <- u;
      let exceedances =
        Array.filter_map sorted ~f:(fun x ->
          if Float.(x >= u) then Some (x -. u) else None)
      in
      t.n_exceedances <- Array.length exceedances;
      t.gpd <- fit_gpd exceedances
    end
  end;
  t.last_fit_count <- t.check_count

(** Check tail risk. Returns approval decision with CVaR. *)
let check t : check_result =
  t.check_count <- t.check_count + 1;
  (* Refit if needed: on first check with enough data, or every refit_interval *)
  let needs_initial_fit =
    t.last_fit_count = 0
    && List.length t.returns >= t.config.min_observations
  in
  if t.check_count - t.last_fit_count >= t.config.refit_interval || needs_initial_fit
  then refit t;
  (* Cold start *)
  if List.length t.returns < t.config.min_observations then
    { approved = true; scale = 1.0; reason = "cold_start"; cvar_cents = 0 }
  else
    match t.gpd with
    | None ->
      { approved = true; scale = 1.0; reason = "not_fitted"; cvar_cents = 0 }
    | Some gpd ->
      (* Infinite mean tail *)
      if Float.(gpd.shape >= 1.0) then
        { approved = false; scale = 0.0; reason = "infinite_mean_tail"; cvar_cents = 0 }
      else
        let n_total = List.length t.returns in
        let var = var_gpd ~gpd ~threshold:t.threshold ~n_total
          ~n_exceed:t.n_exceedances ~confidence:t.config.confidence in
        let cvar = cvar_gpd ~gpd ~var ~threshold:t.threshold in
        let cvar_cents =
          Float.to_int (Float.round_nearest (cvar *. Float.of_int t.config.equity_cents))
        in
        if cvar_cents >= t.config.extreme_cvar_cents then
          { approved = false; scale = 0.0
          ; reason = sprintf "extreme_tail_risk: CVaR %d >= %d cents"
              cvar_cents t.config.extreme_cvar_cents
          ; cvar_cents }
        else if cvar_cents >= t.config.elevated_cvar_cents then
          { approved = true; scale = 0.5
          ; reason = sprintf "elevated_tail_risk: CVaR %d >= %d cents"
              cvar_cents t.config.elevated_cvar_cents
          ; cvar_cents }
        else
          { approved = true; scale = 1.0
          ; reason = "normal_tail_risk"; cvar_cents }

(** Current CVaR in cents (0 if not fitted). *)
let cvar_cents t =
  match t.gpd with
  | None -> 0
  | Some gpd ->
    if Float.(gpd.shape >= 1.0) then 0
    else
      let n_total = List.length t.returns in
      let var = var_gpd ~gpd ~threshold:t.threshold ~n_total
        ~n_exceed:t.n_exceedances ~confidence:t.config.confidence in
      let cvar = cvar_gpd ~gpd ~var ~threshold:t.threshold in
      Float.to_int (Float.round_nearest (cvar *. Float.of_int t.config.equity_cents))

(** Status summary for diagnostics. *)
let summary t =
  [ "returns_count", Int.to_string (List.length t.returns)
  ; "check_count", Int.to_string t.check_count
  ; "threshold", sprintf "%.6f" t.threshold
  ; "n_exceedances", Int.to_string t.n_exceedances
  ; "gpd_shape", (match t.gpd with Some g -> sprintf "%.4f" g.shape | None -> "none")
  ; "gpd_scale", (match t.gpd with Some g -> sprintf "%.4f" g.scale | None -> "none")
  ; "cvar_cents", Int.to_string (cvar_cents t)
  ]
