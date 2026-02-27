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

(* ── Nelder-Mead simplex minimizer ─────────────── *)

(** Nelder-Mead simplex minimizer for small-N problems.
    Returns the best point after max_iter iterations or
    when simplex diameter < tol. *)
let minimize ~f ~x0 ?(max_iter = 1000) ?(tol = 1e-8) () =
  let n = Array.length x0 in
  (* Initialize simplex: x0 + unit perturbations *)
  let simplex =
    Array.init (n + 1) ~f:(fun i ->
      if i = 0 then Array.copy x0
      else
        Array.init n ~f:(fun j ->
          if j = i - 1 then x0.(j) +. 0.05 +. (0.05 *. Float.abs x0.(j))
          else x0.(j)))
  in
  let values = Array.map simplex ~f in
  let centroid = Array.create ~len:n 0.0 in
  let reflect = Array.create ~len:n 0.0 in
  let alpha = 1.0 in
  let gamma = 2.0 in
  let rho = 0.5 in
  let sigma_coeff = 0.5 in
  for _ = 1 to max_iter do
    (* Sort by function value *)
    let order =
      Array.init (n + 1) ~f:Fn.id
      |> Array.sorted_copy ~compare:(fun i j ->
        Float.compare values.(i) values.(j))
    in
    let best_i = order.(0) in
    let worst_i = order.(n) in
    let second_worst_i = order.(n - 1) in
    (* Check convergence: range of values *)
    let range = Float.abs (values.(worst_i) -. values.(best_i)) in
    if Float.(range < tol) then ()
    else (
      (* Compute centroid of all points except worst *)
      Array.fill centroid ~pos:0 ~len:n 0.0;
      for k = 0 to n - 1 do
        let idx = order.(k) in
        for j = 0 to n - 1 do
          centroid.(j) <- centroid.(j) +. simplex.(idx).(j)
        done
      done;
      let n_f = Float.of_int n in
      for j = 0 to n - 1 do
        centroid.(j) <- centroid.(j) /. n_f
      done;
      (* Reflection *)
      for j = 0 to n - 1 do
        reflect.(j) <- centroid.(j) +. alpha *. (centroid.(j) -. simplex.(worst_i).(j))
      done;
      let fr = f reflect in
      if Float.(fr < values.(second_worst_i)) && Float.(fr >= values.(best_i))
      then (
        (* Accept reflection *)
        Array.blit ~src:reflect ~dst:simplex.(worst_i) ~src_pos:0 ~dst_pos:0 ~len:n;
        values.(worst_i) <- fr)
      else if Float.(fr < values.(best_i))
      then (
        (* Expansion *)
        let expand = Array.init n ~f:(fun j ->
          centroid.(j) +. gamma *. (reflect.(j) -. centroid.(j))) in
        let fe = f expand in
        if Float.(fe < fr)
        then (
          Array.blit ~src:expand ~dst:simplex.(worst_i) ~src_pos:0 ~dst_pos:0 ~len:n;
          values.(worst_i) <- fe)
        else (
          Array.blit ~src:reflect ~dst:simplex.(worst_i) ~src_pos:0 ~dst_pos:0 ~len:n;
          values.(worst_i) <- fr))
      else (
        (* Contraction *)
        let contract = Array.init n ~f:(fun j ->
          centroid.(j) +. rho *. (simplex.(worst_i).(j) -. centroid.(j))) in
        let fc = f contract in
        if Float.(fc < values.(worst_i))
        then (
          Array.blit ~src:contract ~dst:simplex.(worst_i) ~src_pos:0 ~dst_pos:0 ~len:n;
          values.(worst_i) <- fc)
        else
          (* Shrink *)
          for k = 1 to n do
            let idx = order.(k) in
            for j = 0 to n - 1 do
              simplex.(idx).(j) <- simplex.(best_i).(j)
                +. sigma_coeff *. (simplex.(idx).(j) -. simplex.(best_i).(j))
            done;
            values.(idx) <- f simplex.(idx)
          done))
  done;
  (* Return best point *)
  let best =
    Array.foldi values ~init:0 ~f:(fun i acc v ->
      if Float.(v < values.(acc)) then i else acc)
  in
  Array.copy simplex.(best)

(** Fit SVI params to market observations via Nelder-Mead.

    Requires >= 6 points. Returns None if too few points
    or if the fit residual (MSE of total variance) exceeds 0.1. *)
let fit (points : vol_point list) ~(spot : float) : params option =
  if List.length points < 6 then None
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
    (* Validate: b > 0, |rho| < 1, sigma > 0, residual < 0.1 *)
    let residual = objective result in
    if Float.(p.b <= 0.0) || Float.(Float.abs p.rho >= 1.0)
       || Float.(p.sigma <= 0.0) || Float.(residual > 0.1)
    then None
    else Some p
