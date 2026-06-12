(** Futures term-structure helpers (Phase B of docs/scoping/futures-into-ocaml.md).

    Pure functions over a futures curve: a lightweight multi-expiry curve type and
    the annualized roll yield / carry between two adjacent maturities. Per the
    scoping note's boundary rule, OCaml owns this term-structure math while Python
    keeps the TSMOM/beta alpha model, continuous-series ingest, and contract-month
    selection — so this module never re-derives the front month or holds a spec
    table; it reasons only about the live curve handed to it.

    Money is integer cents (no float money); roll yield is a unitless annualized
    float (a signal feature, not money). Roll yield is annualized on a 365
    calendar-day basis — NOT directly comparable to TSMOM's 252-observation
    annualization; any caller folding carry into sizing must reconcile the bases. *)

open! Core

(** Quarterly cycle month codes (Mar/Jun/Sep/Dec) — the equity-index futures
    cycle. *)
type month_code =
  | H
  | M
  | U
  | Z
[@@deriving compare, equal, sexp]

(** One listed maturity of a root. [expiry_days] is calendar days to expiry from
    "now"; [settle_cents] keeps money integral. *)
type contract_point =
  { root : string
  ; month_code : month_code
  ; year : int
  ; expiry_days : int
  ; settle_cents : int
  ; open_interest : int option
  ; volume : int option
  }

(** The live curve for one root, ordered near -> far. *)
type curve =
  { root : string
  ; points : contract_point list
  }

type regime =
  | Contango
  | Backwardation
[@@deriving compare, equal, sexp]

let regime_to_string = function
  | Contango -> "contango"
  | Backwardation -> "backwardation"

(** Annualized roll yield between a near and a far maturity (practitioner form):

      roll_yield_ann = ln(F_near / F_far) * 365 / (T_far - T_near)   [calendar days]

    [F_near > F_far] (backwardation) => positive roll yield for a long; [F_near <
    F_far] (contango) => negative. Returns [None] on degenerate inputs
    (non-positive price, or [far_days <= near_days]) rather than producing inf/nan. *)
let roll_yield_ann ~near_cents ~far_cents ~near_days ~far_days : float option =
  if near_cents <= 0 || far_cents <= 0 || far_days <= near_days
  then None
  else (
    let f_near = Float.of_int near_cents in
    let f_far = Float.of_int far_cents in
    let dt_years = Float.of_int (far_days - near_days) /. 365.0 in
    Some (Float.log (f_near /. f_far) /. dt_years))

(** Term-structure regime from two adjacent settles. Near above far = the curve
    slopes down with maturity = backwardation. *)
let regime_of ~near_cents ~far_cents : regime =
  if near_cents > far_cents then Backwardation else Contango
