(** Portfolio Greeks aggregation for delta hedging.

    Computes per-position Greeks and aggregates them across the portfolio.
    Options use Black-Scholes; futures/perps contribute delta = qty * 1.0.

    The key quantity for hedging is [net_delta]:
      net_delta = options_delta + underlying_delta
    where underlying_delta comes from futures/perps positions. *)

open! Core
open Sibyl_contract.Instrument

(** Per-position Greeks snapshot. *)
type position_greeks =
  { position : position
  ; greeks : Sibyl_contract.Greeks.t
  }

(** Portfolio-level Greeks summary. *)
type t =
  { positions : position_greeks list
  ; aggregate : Sibyl_contract.Greeks.t  (** Sum of all per-position Greeks *)
  ; underlying_delta : float             (** Delta from futures/perps only *)
  ; net_delta : float                    (** aggregate.delta + underlying_delta *)
  }

(** Compute time-to-expiry in years from an option's expiry date. *)
let tte_years (expiry_date : Date.t) : float =
  let today = Date.today ~zone:Time_float.Zone.utc in
  let days = Date.diff expiry_date today in
  if days <= 0 then 0.001  (* floor at ~8h to avoid BS error *)
  else Float.of_int days /. 365.0

(** Compute Greeks for a single position. *)
let position_greeks_of
  (pos : position) ~(spot_price : float) ~(vol_override : float option)
  ~(rate : float) : position_greeks
  =
  let qty = Float.of_int pos.quantity in
  match pos.instrument with
  | Future f ->
    (* Futures/perps: delta = quantity * multiplier, everything else zero.
       Deribit/equity: multiplier=1, so qty * 1.0 = qty (unchanged). *)
    let notional_qty = qty *. Float.of_int f.multiplier in
    let greeks =
      { Sibyl_contract.Greeks.delta = notional_qty
      ; gamma = 0.0; theta = 0.0; vega = 0.0; rho = 0.0
      }
    in
    { position = pos; greeks }
  | Option o ->
    let strike = Float.of_int o.strike_cents /. 100.0 in
    let tte = tte_years o.expiry in
    let vol = Option.value vol_override ~default:0.50 in
    let params =
      Sibyl_pricing.Black_scholes.
        { spot = spot_price; strike; tte; vol; rate; option_type = o.option_type }
    in
    let per_unit_greeks =
      match Sibyl_pricing.Black_scholes.greeks params with
      | Ok g when List.for_all [g.delta; g.gamma; g.theta; g.vega; g.rho]
                    ~f:Float.is_finite -> g
      | Ok _ | Error _ -> Sibyl_contract.Greeks.zero
    in
    (* `clamp:false` because a valid low-price option genuinely has large gamma
       (a $1 ATM option is ~6.95/share) and clamping it to the 0.1 bound hid
       that from the portfolio gamma gate — a bound that suppresses risk instead
       of reporting it.

       The bounds do not become "diagnostics" by being unclamped: the violation
       list is bound to `_violations` and DISCARDED right here, so at this call
       site they report nothing to anyone. The real gate is
       `Greeks_risk.check_greeks` on the aggregate, downstream. Wiring these
       per-unit violations into a log or a counter is worth doing; until then
       this call is a pure pass-through and should not be read as a check. *)
    let per_unit_greeks, _violations =
      Sibyl_risk.Greeks_validator.validated_greeks
        Sibyl_risk.Greeks_validator.default_bounds
        ~greeks:per_unit_greeks ~quantity:1
        ~instrument:(instrument_to_string pos.instrument)
        ~clamp:false
    in
    (* Scale by quantity × multiplier for notional exposure.
       Deribit options: multiplier=1 → unchanged.
       US equity options: multiplier=100 → 1 contract = 100 shares delta. *)
    let notional_qty = qty *. Float.of_int o.multiplier in
    let greeks = Sibyl_contract.Greeks.scale per_unit_greeks notional_qty in
    { position = pos; greeks }
  | Binary _ ->
    (* Binaries have no meaningful Greeks in this context *)
    { position = pos; greeks = Sibyl_contract.Greeks.zero }

(** Build portfolio from positions list. *)
let from_positions
  (positions : position list) ~(spot_price : float)
  ~(vol_override : float option) ~(rate : float) : t
  =
  let pg_list =
    List.map positions ~f:(fun pos ->
      position_greeks_of pos ~spot_price ~vol_override ~rate)
  in
  let aggregate =
    Sibyl_contract.Greeks.sum (List.map pg_list ~f:(fun pg -> pg.greeks))
  in
  (* underlying_delta: delta from futures/perps only *)
  let underlying_delta =
    List.fold pg_list ~init:0.0 ~f:(fun acc pg ->
      match pg.position.instrument with
      | Future _ -> acc +. pg.greeks.delta
      | _ -> acc)
  in
  let net_delta = aggregate.delta in
  { positions = pg_list; aggregate; underlying_delta; net_delta }

(** Update portfolio after a fill by adding/updating the position. *)
let apply_fill (t : t) (fill : fill) ~(spot_price : float) ~(rate : float) : t =
  let key = instrument_to_string fill.instrument in
  let signed_qty = fill.quantity * side_sign fill.side in
  (* Update or create the position *)
  let updated_positions =
    let found = ref false in
    let updated =
      List.map t.positions ~f:(fun pg ->
        let pk = instrument_to_string pg.position.instrument in
        if String.equal pk key
        then (
          found := true;
          let old_qty = pg.position.quantity in
          let new_total = old_qty + signed_qty in
          let increasing =
            (old_qty >= 0 && signed_qty > 0) || (old_qty <= 0 && signed_qty < 0)
          in
          let new_avg =
            if increasing then
              let abs_old = Float.abs (Float.of_int old_qty) in
              let abs_new = Float.of_int (abs signed_qty) in
              if Float.(abs_old +. abs_new > 0.0)
              then Float.to_int (Float.round_nearest
                     ((Float.of_int pg.position.avg_price_cents *. abs_old
                       +. Float.of_int fill.price_cents *. abs_new)
                      /. (abs_old +. abs_new)))
              else fill.price_cents
            else if (old_qty > 0 && new_total < 0)
                    || (old_qty < 0 && new_total > 0) then
              fill.price_cents  (* the residual opens at this fill's price *)
            else
              pg.position.avg_price_cents
          in
          let new_pos =
            { pg.position with
              quantity = new_total
            ; avg_price_cents = new_avg
            }
          in
          new_pos)
        else pg.position)
    in
    if !found
    then updated
    else
      let new_pos =
        { instrument = fill.instrument
        ; quantity = signed_qty
        ; avg_price_cents = fill.price_cents
        ; unrealized_pnl_cents = 0
        }
      in
      new_pos :: updated
  in
  (* Re-derive vol_override from current positions — use None (default 0.50) *)
  from_positions updated_positions ~spot_price ~vol_override:None ~rate

(** Check if portfolio needs hedging based on delta tolerance. *)
let needs_hedge (t : t) ~(tolerance : float) : bool =
  Float.(Float.abs t.net_delta > tolerance)
