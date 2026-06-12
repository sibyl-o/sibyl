(** Calendar-spread fair value under cost-of-carry (Phase B of
    docs/scoping/futures-into-ocaml.md).

      F(T)        = S * e^((r - q) * T)
      spread_fair = F(T1) - F(T2)              (T1 < T2)
      slope       = ln(F(T1) / F(T2)) = (r - q)(T1 - T2)

    The residual [market_spread - spread_fair] is the tradeable mispricing.

    KNOWN LIMITATION (gate before any strategy trades the residual): a flat
    continuous dividend yield [q] systematically misprices an equity-index
    calendar spread, because index dividends are discrete and lumpy — the realized
    dividend strip between T1 and T2 dominates, not a smooth yield. This module
    ships as a pricing library only (no consumer yet); the residual signal must be
    gated on an expected discrete-dividend strip (or a forward per-expiry q) before
    any harvester strategy trades it.

    Money is integer cents at the boundary; rates are decimals here (the kernel
    handler converts from basis points). *)

open! Core

(** Cost-of-carry forward in cents (float; round at the boundary). *)
let forward_cents ~spot_cents ~rate ~div_yield ~tte_years : float =
  Float.of_int spot_cents *. Float.exp ((rate -. div_yield) *. tte_years)

(** Fair calendar-spread value F(T1) - F(T2) in cents (rounded to the nearest
    cent). Valid domain is t2 > t1 >= 0; returns [None] if [t1_years < 0],
    [t1_years >= t2_years], or [spot_cents <= 0]. Sign convention: contango
    (r > q) gives a negative near-minus-far spread. *)
let spread_fair_cents ~spot_cents ~rate ~div_yield ~t1_years ~t2_years : int option =
  if spot_cents <= 0 || Float.(t1_years < 0.0) || Float.(t1_years >= t2_years)
  then None
  else (
    let f1 = forward_cents ~spot_cents ~rate ~div_yield ~tte_years:t1_years in
    let f2 = forward_cents ~spot_cents ~rate ~div_yield ~tte_years:t2_years in
    Some (Float.iround_nearest_exn (f1 -. f2)))

(** Term-structure slope ln(F(T1)/F(T2)) = (r - q)(T1 - T2). Negative under
    contango (r > q, T1 < T2). *)
let slope ~rate ~div_yield ~t1_years ~t2_years : float =
  (rate -. div_yield) *. (t1_years -. t2_years)
