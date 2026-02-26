(** Margin estimation — Layer 2 of the risk hierarchy.

    Phase 1: simple heuristic margin (% of notional).
    Phase 3: exchange-specific SPAN/TIMS margin models.

    All values in cents. *)

open! Core
open Sibyl_contract.Instrument

(** Margin parameters. *)
type config =
  { option_margin_pct : float    (** % of notional for options *)
  ; future_margin_pct : float    (** % of notional for futures *)
  ; binary_margin_pct : float    (** % of notional for binaries *)
  }
[@@deriving sexp]

let default_config =
  { option_margin_pct = 0.15    (* 15% of notional *)
  ; future_margin_pct = 0.10    (* 10% of notional *)
  ; binary_margin_pct = 1.00    (* 100% for binaries — max loss is price *)
  }

(** Estimate margin requirement for a single position (cents). *)
let estimate_margin (config : config) (instrument : instrument) ~price_cents ~quantity =
  let notional = Int.abs (price_cents * quantity) in
  let pct =
    match instrument with
    | Option _ -> config.option_margin_pct
    | Future _ -> config.future_margin_pct
    | Binary _ -> config.binary_margin_pct
  in
  Float.to_int (Float.of_int notional *. pct)

(** Check if a new order would exceed available margin. *)
let check_margin (config : config) ~available_cents ~(order : order) : bool =
  let required =
    estimate_margin
      config
      order.instrument
      ~price_cents:order.price_cents
      ~quantity:order.quantity
  in
  available_cents >= required
