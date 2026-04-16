(** SPAN-like margin estimation for options positions.

    Replaces the 15% flat heuristic with position-aware margin:

    Naked short put:  20% of underlying + premium - OTM amount (min 10%)
    Naked short call: 20% of underlying + premium - OTM amount (min 10%)
    Vertical spread:  width between strikes (max loss)
    Iron condor:      max(put spread width, call spread width)
    Covered call:     0% additional (shares cover the obligation)
    Cash-secured put: strike price × 100 (full collateral)
    Long options:     0% margin (debit position)
    Butterfly:        max loss = debit paid

    Reference: CBOE Margin Manual, Reg-T requirements. *)

open! Core

type position_type =
  | Naked_short_put
  | Naked_short_call
  | Cash_secured_put
  | Covered_call
  | Vertical_spread of float   (** width between strikes in dollars *)
  | Iron_condor of float       (** max spread width in dollars *)
  | Butterfly of float         (** max loss = debit paid in dollars *)
  | Calendar_spread of float   (** debit paid *)
  | Long_option                (** no margin — debit position *)

(** Compute Reg-T margin requirement for a single position. *)
let margin_per_position
    ~(pos_type : position_type)
    ~(spot : float)
    ~(strike : float)
    ~(premium : float)
    ~(quantity : int)
  : float =
  let q = Float.of_int quantity *. 100.0 in  (* contract multiplier *)
  match pos_type with
  | Naked_short_put ->
    (* 20% of underlying + premium received - OTM amount, min 10% *)
    let otm_amount = Float.max 0.0 (strike -. spot) in  (* for puts: OTM when strike < spot *)
    let std_margin = (0.20 *. spot +. premium -. otm_amount) *. q in
    let min_margin = 0.10 *. spot *. q in
    Float.max std_margin min_margin

  | Naked_short_call ->
    let otm_amount = Float.max 0.0 (spot -. strike) in  (* for calls: OTM when strike > spot *)
    let std_margin = (0.20 *. spot +. premium -. otm_amount) *. q in
    let min_margin = 0.10 *. spot *. q in
    Float.max std_margin min_margin

  | Cash_secured_put ->
    (* Full cash collateral = strike × 100 × qty *)
    strike *. q

  | Covered_call ->
    (* No additional margin — shares cover *)
    0.0

  | Vertical_spread width ->
    (* Max loss = width × 100 × qty *)
    width *. q

  | Iron_condor width ->
    (* Max loss = wider spread width × 100 × qty *)
    width *. q

  | Butterfly debit ->
    (* Max loss = debit paid *)
    debit *. q

  | Calendar_spread debit ->
    debit *. q

  | Long_option ->
    0.0  (* no margin for long positions — already paid *)

(** Compute total portfolio margin requirement. *)
type portfolio_margin =
  { total_margin_required : float
  ; margin_utilization_pct : float  (** margin_used / equity *)
  ; n_naked_shorts : int
  ; n_spreads : int
  ; n_covered : int
  }

(** Summary of margin for logging/IPC. *)
let to_string (m : portfolio_margin) =
  sprintf "Margin: $%.2f (%.1f%% util, %d naked, %d spreads, %d covered)"
    m.total_margin_required
    (m.margin_utilization_pct *. 100.0)
    m.n_naked_shorts m.n_spreads m.n_covered
