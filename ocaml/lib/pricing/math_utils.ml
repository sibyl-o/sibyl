(** Mathematical utilities for pricing.

    Provides standard normal PDF/CDF without external numerical libraries.
    Uses Abramowitz & Stegun formula 26.2.17 for Φ(x),
    accurate to ~7.5e-8. *)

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
