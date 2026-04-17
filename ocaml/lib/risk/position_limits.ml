(** Position limits — notional-based exposure caps for derivatives.

    4 sub-layers:
    1. Single position: max notional per instrument (% of equity)
    2. Total exposure: max total notional across all instruments (% of equity)
    3. Underlying concentration: max notional per underlying (% of equity)
    4. Margin reserve: min available margin (% of equity)

    All monetary values in cents. *)

open! Core
open Sibyl_contract.Instrument

type config =
  { max_position_pct : float          (** Max notional per instrument, default 0.15 *)
  ; max_exposure_pct : float          (** Max total notional, default 0.50 *)
  ; max_underlying_pct : float        (** Max per underlying, default 0.30 *)
  ; min_margin_reserve_pct : float    (** Min available margin %, default 0.30 *)
  }
[@@deriving sexp]

let default_config =
  { max_position_pct = 0.15
  ; max_exposure_pct = 0.50
  ; max_underlying_pct = 0.30
  ; min_margin_reserve_pct = 0.30
  }

type check_result =
  { approved : bool
  ; reason : string
  ; layer : string
  ; original_quantity : int
  ; allowed_quantity : int
  }

(** Per-instrument contract multiplier. For options, this is the
    share-equivalent multiplier (typically 100 — 1 option contract =
    100 shares). For equities and prediction-market binaries it's 1.
    Pulling it from the Instrument type ensures notional reflects the
    true dollar exposure, not the per-share price. *)
let multiplier_of_instrument = function
  | Option opt -> opt.multiplier
  | Future f -> f.multiplier
  | Binary _ -> 1

(** Notional value of a position in cents, applying the instrument
    multiplier. For options: premium × qty × 100. For equities: price × qty.
    Previously this function ignored the multiplier — option positions
    were reported at 1/100th of their real dollar exposure, letting trades
    pass limits that should have blocked them. *)
let notional_cents ~instrument ~price_cents ~quantity =
  let mult = multiplier_of_instrument instrument in
  Int.abs (price_cents * quantity * mult)

(** Check a proposed order against single-position limit.
    Sums existing notional for same instrument + proposed order.
    Reduces quantity if needed to fit within limit. *)
let check_single_position
  (config : config)
  ~(positions : position list)
  ~(total_equity_cents : int)
  ~(order : order)
  =
  if total_equity_cents <= 0 then
    { approved = false; reason = "zero equity"; layer = "position_size"
    ; original_quantity = order.quantity; allowed_quantity = 0 }
  else
    let max_notional =
      Float.to_int (Float.of_int total_equity_cents *. config.max_position_pct)
    in
    (* Existing notional for this instrument *)
    let existing_notional =
      List.fold positions ~init:0 ~f:(fun acc p ->
        if equal_instrument p.instrument order.instrument
        then acc + notional_cents ~instrument:p.instrument
          ~price_cents:p.avg_price_cents ~quantity:p.quantity
        else acc)
    in
    let proposed_notional =
      notional_cents ~instrument:order.instrument
        ~price_cents:order.price_cents ~quantity:order.quantity
    in
    let total = existing_notional + proposed_notional in
    if total <= max_notional then
      { approved = true; reason = "within limit"
      ; layer = "position_size"
      ; original_quantity = order.quantity
      ; allowed_quantity = order.quantity }
    else
      let headroom = max_notional - existing_notional in
      let mult = multiplier_of_instrument order.instrument in
      let per_contract_cents = Int.abs order.price_cents * mult in
      let allowed_qty =
        if headroom <= 0 || per_contract_cents = 0 then 0
        else headroom / per_contract_cents
      in
      { approved = allowed_qty > 0
      ; reason = sprintf "position notional %d/%d cents (%.1f%% of equity)"
          total max_notional
          (Float.of_int total /. Float.of_int total_equity_cents *. 100.0)
      ; layer = "position_size"
      ; original_quantity = order.quantity
      ; allowed_quantity = allowed_qty }

(** Check total exposure across all instruments. *)
let check_total_exposure
  (config : config)
  ~(positions : position list)
  ~(total_equity_cents : int)
  ~(order : order)
  =
  if total_equity_cents <= 0 then
    { approved = false; reason = "zero equity"; layer = "total_exposure"
    ; original_quantity = order.quantity; allowed_quantity = 0 }
  else
    let max_notional =
      Float.to_int (Float.of_int total_equity_cents *. config.max_exposure_pct)
    in
    let existing_total =
      List.fold positions ~init:0 ~f:(fun acc p ->
        acc + notional_cents ~instrument:p.instrument
          ~price_cents:p.avg_price_cents ~quantity:p.quantity)
    in
    let proposed_notional =
      notional_cents ~instrument:order.instrument
        ~price_cents:order.price_cents ~quantity:order.quantity
    in
    let total = existing_total + proposed_notional in
    if total <= max_notional then
      { approved = true; reason = "within limit"
      ; layer = "total_exposure"
      ; original_quantity = order.quantity
      ; allowed_quantity = order.quantity }
    else
      let headroom = max_notional - existing_total in
      let mult = multiplier_of_instrument order.instrument in
      let per_contract_cents = Int.abs order.price_cents * mult in
      let allowed_qty =
        if headroom <= 0 || per_contract_cents = 0 then 0
        else headroom / per_contract_cents
      in
      { approved = allowed_qty > 0
      ; reason = sprintf "total exposure %d/%d cents (%.1f%% of equity)"
          total max_notional
          (Float.of_int total /. Float.of_int total_equity_cents *. 100.0)
      ; layer = "total_exposure"
      ; original_quantity = order.quantity
      ; allowed_quantity = allowed_qty }

(** Check underlying concentration (groups all instruments by underlying). *)
let check_underlying_concentration
  (config : config)
  ~(positions : position list)
  ~(total_equity_cents : int)
  ~(order : order)
  =
  if total_equity_cents <= 0 then
    { approved = false; reason = "zero equity"; layer = "underlying_concentration"
    ; original_quantity = order.quantity; allowed_quantity = 0 }
  else
    let max_notional =
      Float.to_int (Float.of_int total_equity_cents *. config.max_underlying_pct)
    in
    let order_underlying = underlying_of order.instrument in
    (* Sum existing notional for same underlying *)
    let existing_underlying =
      List.fold positions ~init:0 ~f:(fun acc p ->
        if String.equal (underlying_of p.instrument) order_underlying
        then acc + notional_cents ~instrument:p.instrument
          ~price_cents:p.avg_price_cents ~quantity:p.quantity
        else acc)
    in
    let proposed_notional =
      notional_cents ~instrument:order.instrument
        ~price_cents:order.price_cents ~quantity:order.quantity
    in
    let total = existing_underlying + proposed_notional in
    if total <= max_notional then
      { approved = true; reason = "within limit"
      ; layer = "underlying_concentration"
      ; original_quantity = order.quantity
      ; allowed_quantity = order.quantity }
    else
      let headroom = max_notional - existing_underlying in
      let mult = multiplier_of_instrument order.instrument in
      let per_contract_cents = Int.abs order.price_cents * mult in
      let allowed_qty =
        if headroom <= 0 || per_contract_cents = 0 then 0
        else headroom / per_contract_cents
      in
      { approved = allowed_qty > 0
      ; reason = sprintf "%s concentration %d/%d cents (%.1f%% of equity)"
          order_underlying total max_notional
          (Float.of_int total /. Float.of_int total_equity_cents *. 100.0)
      ; layer = "underlying_concentration"
      ; original_quantity = order.quantity
      ; allowed_quantity = allowed_qty }

(** Margin rate by instrument type.
    - Binary contracts are fully collateralized (100%)
    - Futures require initial margin (~5%)
    - Options require premium + margin (~15%) *)
let margin_rate_of_instrument = function
  | Binary _ -> 1.0
  | Future _ -> 0.05
  | Option _ -> 0.15

(** Check margin reserve (min available margin after order). *)
let check_margin_reserve
  (config : config)
  ~(available_margin_cents : int)
  ~(total_equity_cents : int)
  ~(order : order)
  =
  if total_equity_cents <= 0 then
    { approved = false; reason = "zero equity"; layer = "margin_reserve"
    ; original_quantity = order.quantity; allowed_quantity = 0 }
  else
    let min_reserve =
      Float.to_int (Float.of_int total_equity_cents *. config.min_margin_reserve_pct)
    in
    let margin_rate = margin_rate_of_instrument order.instrument in
    let order_margin =
      Float.to_int (Float.of_int (notional_cents ~instrument:order.instrument
                                    ~price_cents:order.price_cents
                                    ~quantity:order.quantity) *. margin_rate)
    in
    let remaining = available_margin_cents - order_margin in
    if remaining >= min_reserve then
      { approved = true; reason = "within limit"
      ; layer = "margin_reserve"
      ; original_quantity = order.quantity
      ; allowed_quantity = order.quantity }
    else
      { approved = false
      ; reason = sprintf "margin after order %d < reserve %d cents"
          remaining min_reserve
      ; layer = "margin_reserve"
      ; original_quantity = order.quantity
      ; allowed_quantity = 0 }

(** Run all 4 checks in order. Returns first failure or approval.
    If quantity would be reduced, uses the reduced quantity. *)
let check
  (config : config)
  ~(positions : position list)
  ~(total_equity_cents : int)
  ~(available_margin_cents : int)
  ~(order : order)
  =
  let r1 = check_single_position config ~positions ~total_equity_cents ~order in
  if not r1.approved && r1.allowed_quantity = 0 then r1
  else
    let effective_qty = r1.allowed_quantity in
    let order' = { order with quantity = effective_qty } in
    let r2 = check_total_exposure config ~positions ~total_equity_cents ~order:order' in
    if not r2.approved && r2.allowed_quantity = 0 then r2
    else
      let effective_qty2 = r2.allowed_quantity in
      let order'' = { order' with quantity = effective_qty2 } in
      let r3 = check_underlying_concentration config ~positions
                 ~total_equity_cents ~order:order'' in
      if not r3.approved && r3.allowed_quantity = 0 then r3
      else
        let effective_qty3 = r3.allowed_quantity in
        let order''' = { order'' with quantity = effective_qty3 } in
        let r4 = check_margin_reserve config ~available_margin_cents
                   ~total_equity_cents ~order:order''' in
        if not r4.approved then r4
        else
          (* Return with the final possibly-reduced quantity *)
          { approved = true
          ; reason = "all checks passed"
          ; layer = "approved"
          ; original_quantity = order.quantity
          ; allowed_quantity = effective_qty3
          }
