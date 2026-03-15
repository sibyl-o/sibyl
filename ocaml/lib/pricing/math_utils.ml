(** Mathematical utilities for pricing.

    Provides standard normal PDF/CDF without external numerical libraries.
    Uses Abramowitz & Stegun formula 26.2.17 for Φ(x),
    accurate to ~7.5e-8.

    Also provides a Nelder-Mead simplex optimizer for small-N calibration
    problems (SVI, SABR, Heston). *)

open! Core

let pi = Float.pi

(** Standard normal probability density function. *)
let norm_pdf x =
  Float.exp (-0.5 *. x *. x) /. Float.sqrt (2.0 *. pi)

(** Standard normal cumulative distribution function.

    Abramowitz & Stegun approximation 26.2.17.
    Max absolute error < 7.5e-8 over the entire real line. *)
let norm_cdf x =
  if Float.compare x (-10.0) < 0
  then 0.0
  else if Float.compare x 10.0 > 0
  then 1.0
  else (
    (* A&S 26.2.17 coefficients *)
    let b1 = 0.319381530 in
    let b2 = -0.356563782 in
    let b3 = 1.781477937 in
    let b4 = -1.821255978 in
    let b5 = 1.330274429 in
    let p = 0.2316419 in
    let ax = Float.abs x in
    let t = 1.0 /. (1.0 +. (p *. ax)) in
    (* Horner evaluation: poly = ((((b5*t + b4)*t + b3)*t + b2)*t + b1)*t *)
    let poly =
      ((((b5 *. t +. b4) *. t +. b3) *. t +. b2) *. t +. b1) *. t
    in
    let q = norm_pdf ax *. poly in
    if Float.compare x 0.0 >= 0
    then 1.0 -. q
    else q)

(* ── Gamma function (Lanczos approximation) ────── *)

(** Gamma function via Lanczos approximation (g=7, 9 coefficients).
    ~15-digit accuracy for positive real arguments.
    Used by fractional Riccati solver for Γ(α) and Γ(α+1). *)
let rec gamma x =
  if Float.(x <= 0.0) then Float.nan
  else
    let g = 7.0 in
    let c = [|
      0.99999999999980993;
      676.5203681218851;
      -1259.1392167224028;
      771.32342877765313;
      -176.61502916214059;
      12.507343278686905;
      -0.13857109526572012;
      9.9843695780195716e-6;
      1.5056327351493116e-7;
    |] in
    if Float.(x < 0.5) then
      (* Reflection formula: Γ(z)Γ(1-z) = π/sin(πz) *)
      pi /. (Float.sin (pi *. x) *. gamma (1.0 -. x))
    else
      let z = x -. 1.0 in
      let ag = ref c.(0) in
      for i = 1 to 8 do
        ag := !ag +. c.(i) /. (z +. Float.of_int i)
      done;
      let t = z +. g +. 0.5 in
      Float.sqrt (2.0 *. pi) *. (t ** (z +. 0.5)) *. Float.exp (Float.neg t) *. !ag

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
  let converged = ref false in
  for _ = 1 to max_iter do
    if not !converged then begin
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
    if Float.(range < tol) then converged := true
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
    end
  done;
  (* Return best point *)
  let best =
    Array.foldi values ~init:0 ~f:(fun i acc v ->
      if Float.(v < values.(acc)) then i else acc)
  in
  Array.copy simplex.(best)
