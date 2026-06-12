(** Perpetual-futures risk math (T2a of docs/scoping/crypto-derivatives-depth.md).

    Pure, stateless, fully unit-testable: funding (Deribit premium-with-dampener),
    maintenance margin, liquidation price (linear AND inverse/coin-margined),
    bankruptcy price, and liquidation distance. These are the *closed forms* the
    crypto-derivatives design produced after adversarial review — they correct the
    original draft's funding dead-band, linear-liq approximation, and inverse-liq
    algebra (see the scoping note's "why the formula corrections matter").

    In production these are the cross-check / fallback path; Deribit's published
    [estimated_liquidation_price] / [funding_rate] are the primary inputs (T2b).
    All prices are integer cents; funding rates / leverage / margin fractions are
    unitless floats. Rounding of liquidation prices is CONSERVATIVE — toward mark
    (ceil for longs, floor for shorts) — so any residual error shrinks the
    reported distance, never inflates it. *)

open! Core

type settlement =
  | Linear   (** USDT/USDC-margined; PnL linear in price *)
  | Inverse  (** coin-margined, USD-quoted; PnL convex in 1/P *)
[@@deriving sexp, equal, compare]

let settlement_to_string = function
  | Linear -> "linear"
  | Inverse -> "inverse"

let settlement_of_string s =
  match String.lowercase s with
  | "inverse" -> Inverse
  | _ -> Linear

(** Deribit 8h funding with the TRUE ±[damp] dampener (damp = 0.0005 = ±0.05%):

      funding_8h = max(damp, premium) + min(-damp, premium) + interest_8h

    which is exactly 0 inside |premium| ≤ damp (the dead-band), and [premium ∓ damp]
    outside it, then clamped to ±[cap]. [premium = (mark - index) / index].
    Returns [None] when [index_cents = 0] (fail-closed: no inf/nan). *)
let deribit_funding_8h ~mark_cents ~index_cents ~damp ~interest_8h ~cap : float option =
  if index_cents = 0
  then None
  else (
    let premium = Float.of_int (mark_cents - index_cents) /. Float.of_int index_cents in
    let fr = Float.max damp premium +. Float.min (-.damp) premium +. interest_8h in
    Some (Float.max (-.cap) (Float.min cap fr)))

(** Funding PnL over a hold, in cents, on USD notional. Positive funding => longs
    PAY (negative PnL for a long), shorts receive. *)
let funding_pnl_cents ~funding_8h ~notional_cents ~hold_hours ~is_long : int =
  let frac = hold_hours /. 8.0 in
  let signed = (if is_long then -1.0 else 1.0) *. funding_8h *. Float.of_int notional_cents *. frac in
  (* Fail-soft: a non-finite or out-of-int-range magnitude (e.g. a poisoned
     funding rate or notional) yields 0 rather than raising out of this pure
     helper — matches the module's fail-closed convention. *)
  if Float.is_finite signed && Float.(abs signed < 4.0e18)
  then Float.iround_nearest_exn signed
  else 0

(** Size-tiered maintenance-margin rate: [mm_base + size_increment * |pos_coin|]. *)
let mm_rate ~mm_base ~size_increment ~pos_coin : float =
  mm_base +. (size_increment *. Float.abs pos_coin)

(* Positive, finite leverage is required for any liquidation/bankruptcy price.
   Catches nan/inf (via is_finite — nan would otherwise bypass < / <= guards) and
   the non-physical lev <= 0 region. *)
let valid_lev lev = Float.is_finite lev && Float.(lev > 0.0)

(* Conservative integer cents toward mark (ceil long / floor short), fail-closed:
   a non-finite, non-positive, or out-of-int-range price => [None]. This guards
   [iround_*_exn] from raising on inf/nan/overflow AND prevents an undefined
   negative liquidation price (e.g. mmr_eff >= 1) from reaching a risk gate as a
   spurious [Some]. *)
let to_cents ~is_long raw : int option =
  if Float.is_finite raw && Float.(raw > 0.0) && Float.(raw < 4.0e18)
  then Some (if is_long then Float.iround_up_exn raw else Float.iround_down_exn raw)
  else None

(** Linear (USDT-margined) isolated liquidation price, cents — EXACT divisor form
    (not the first-order approximation, which errs optimistically for shorts):

      liq_long  = entry * (1 - 1/L) / (1 - mmr_eff)
      liq_short = entry * (1 + 1/L) / (1 + mmr_eff)

    [mmr_eff] folds in fees (mmr + taker_fee). [None] on non-positive/non-finite
    leverage, or a non-positive/non-finite/overflowing result (e.g. mmr_eff >= 1
    drives a long liq price <= 0). *)
let liq_price_linear_cents ~entry_cents ~lev ~mmr_eff ~is_long : int option =
  if not (valid_lev lev)
  then None
  else (
    let e = Float.of_int entry_cents in
    let raw =
      if is_long
      then e *. (1.0 -. (1.0 /. lev)) /. (1.0 -. mmr_eff)
      else e *. (1.0 +. (1.0 /. lev)) /. (1.0 +. mmr_eff)
    in
    to_cents ~is_long raw)

(** Inverse (coin-margined) isolated liquidation price, cents — CORRECTED
    coin-margined algebra:

      liq_long  = entry * (1 + mmr_eff) * L / (L + 1)
      liq_short = entry * (1 - mmr_eff) * L / (L - 1)

    Requires positive, finite leverage. A short at [L <= 1] has no liquidation in
    the domain (denominator L-1 <= 0) => [None]. Any non-finite/overflowing or
    non-positive result => [None] (fail-closed: the caller treats "no liq price"
    as "must source the exchange value"). *)
let liq_price_inverse_cents ~entry_cents ~lev ~mmr_eff ~is_long : int option =
  if not (valid_lev lev)
  then None
  else (
    let e = Float.of_int entry_cents in
    if is_long
    then to_cents ~is_long (e *. (1.0 +. mmr_eff) *. lev /. (lev +. 1.0))
    else if Float.(lev <= 1.0)
    then None
    else to_cents ~is_long (e *. (1.0 -. mmr_eff) *. lev /. (lev -. 1.0)))

(** Liquidation price dispatched on settlement. *)
let liq_price_cents ~settlement ~entry_cents ~lev ~mmr_eff ~is_long : int option =
  match settlement with
  | Linear -> liq_price_linear_cents ~entry_cents ~lev ~mmr_eff ~is_long
  | Inverse -> liq_price_inverse_cents ~entry_cents ~lev ~mmr_eff ~is_long

(** Bankruptcy price (mmr = 0, fee = 0), cents, settlement-aware:

      linear  long = entry * (1 - 1/L)     short = entry * (1 + 1/L)
      inverse long = entry * L / (L + 1)   short = entry * L / (L - 1)

    [None] on non-positive/non-finite leverage, an inverse short at [L <= 1], or a
    non-positive/overflowing result. *)
let bankruptcy_cents ~settlement ~entry_cents ~lev ~is_long : int option =
  if not (valid_lev lev)
  then None
  else (
    let e = Float.of_int entry_cents in
    match settlement with
    | Linear ->
      to_cents ~is_long
        (if is_long then e *. (1.0 -. (1.0 /. lev)) else e *. (1.0 +. (1.0 /. lev)))
    | Inverse ->
      if is_long
      then to_cents ~is_long (e *. lev /. (lev +. 1.0))
      else if Float.(lev <= 1.0)
      then None
      else to_cents ~is_long (e *. lev /. (lev -. 1.0)))

(** Fractional distance from mark to liquidation: [|mark - liq| / mark]. 0 when
    [mark_cents = 0] (degenerate). *)
let liq_distance_pct ~mark_cents ~liq_cents : float =
  if mark_cents = 0
  then 0.0
  else Float.abs (Float.of_int (mark_cents - liq_cents)) /. Float.of_int mark_cents
