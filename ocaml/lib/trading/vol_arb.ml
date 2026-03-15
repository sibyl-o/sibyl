(** Volatility surface arbitrage strategy.

    Buys underpriced vol, sells overpriced vol relative to a fitted
    surface (SVI or SABR).  Delta-hedges each option leg via the configured perp.

    Algorithm:
    1. Periodically refit surface from options orderbook IV
    2. Score each option: z = (market_iv - fair_iv) / fair_iv
    3. |z| > entry_z  → open new vol position (buy cheap / sell rich)
    4. |z| < exit_z   → close existing vol position
    5. Attach delta-hedge leg to each entry signal *)

open! Core
open Sibyl_contract.Instrument

(** Which volatility surface model to use. *)
type surface_model = SVI | SABR | Heston | Rough_heston

(** Strategy configuration. *)
type config =
  { entry_z : float            (** z-score threshold to open *)
  ; exit_z : float             (** z-score threshold to close *)
  ; max_lots : int             (** max signals per tick *)
  ; refit_ticks : int          (** refit SVI every N ticks *)
  ; instrument : instrument    (** perp/future for delta hedge *)
  ; rate : float               (** risk-free rate for BS *)
  ; surface_model : surface_model  (** SVI or SABR, default SVI *)
  }

(** A tracked open position in vol-arb. *)
type vol_position =
  { instrument : instrument
  ; quantity : int  (** positive = long vol, negative = short vol *)
  }

(** Strategy state. *)
type state =
  { surface : Sibyl_pricing.Vol_surface.params option
  ; sabr_surface : Sibyl_pricing.Sabr.params option
  ; heston_surface : Sibyl_pricing.Heston.params option
  ; rough_heston_surface : Sibyl_pricing.Rough_heston.params option
  ; positions : vol_position list
  ; ticks_since_fit : int
  ; spot_price : float
  ; config : config
  }

(** Create initial state from config. *)
let create (config : config) ~(spot_price : float) : state =
  { surface = None
  ; sabr_surface = None
  ; heston_surface = None
  ; rough_heston_surface = None
  ; positions = []
  ; ticks_since_fit = 0
  ; spot_price
  ; config
  }

(** Extract IV observations from an options orderbook.

    For each option instrument with a valid mid-price, compute the
    Black-Scholes implied vol and build a {!Vol_surface.vol_point}. *)
let extract_vol_points (orderbooks : orderbook list) ~(spot : float) ~(rate : float)
  : Sibyl_pricing.Vol_surface.vol_point list
  =
  List.filter_map orderbooks ~f:(fun ob ->
    match ob.instrument with
    | Option o ->
      (match mid_price_cents ob with
       | None -> None
       | Some mid_cents ->
         let strike = Float.of_int o.strike_cents /. 100.0 in
         let tte = Portfolio.tte_years o.expiry in
         let market_price = Float.of_int mid_cents /. 100.0 in
         if Float.(market_price <= 0.0) then None
         else
           (match
              Sibyl_pricing.Black_scholes.implied_vol
                ~spot ~strike ~tte ~rate ~option_type:o.option_type
                ~market_price ()
            with
            | None -> None
            | Some iv ->
              let log_moneyness = Float.log (strike /. spot) in
              Some Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv; log_moneyness }))
    | _ -> None)

(** Score a single option against the fitted surface (SVI or SABR).

    Returns [Some z] where z = (market_iv - fair_iv) / fair_iv,
    or [None] if the surface cannot interpolate at this point. *)
let score_option_svi
  (params : Sibyl_pricing.Vol_surface.params)
  ~(spot : float)
  ~(strike : float)
  ~(tte : float)
  ~(market_iv : float)
  : float option
  =
  let log_moneyness = Float.log (strike /. spot) in
  match Sibyl_pricing.Vol_surface.interpolate_vol params ~log_moneyness ~tte with
  | None -> None
  | Some fair_iv ->
    if Float.(fair_iv <= 1e-12) then None
    else Some ((market_iv -. fair_iv) /. fair_iv)

let score_option_sabr
  (params : Sibyl_pricing.Sabr.params)
  ~(spot : float)
  ~(strike : float)
  ~(tte : float)
  ~(rate : float)
  ~(market_iv : float)
  : float option
  =
  let fwd = spot *. Float.exp (rate *. tte) in
  match Sibyl_pricing.Sabr.implied_vol params ~f:fwd ~k:strike ~tte with
  | None -> None
  | Some fair_iv ->
    if Float.(fair_iv <= 1e-12) then None
    else Some ((market_iv -. fair_iv) /. fair_iv)

let score_option_heston
  (params : Sibyl_pricing.Heston.params)
  ~(spot : float)
  ~(strike : float)
  ~(tte : float)
  ~(rate : float)
  ~(market_iv : float)
  : float option
  =
  let fwd = spot *. Float.exp (rate *. tte) in
  match Sibyl_pricing.Heston.implied_vol params ~f:fwd ~k:strike ~tte ~rate with
  | None -> None
  | Some fair_iv ->
    if Float.(fair_iv <= 1e-12) then None
    else Some ((market_iv -. fair_iv) /. fair_iv)

let score_option_rough_heston
  (params : Sibyl_pricing.Rough_heston.params)
  ~(spot : float)
  ~(strike : float)
  ~(tte : float)
  ~(rate : float)
  ~(market_iv : float)
  : float option
  =
  let fwd = spot *. Float.exp (rate *. tte) in
  match Sibyl_pricing.Rough_heston.implied_vol params ~f:fwd ~k:strike ~tte ~rate () with
  | None -> None
  | Some fair_iv ->
    if Float.(fair_iv <= 1e-12) then None
    else Some ((market_iv -. fair_iv) /. fair_iv)

(** Unified score_option that dispatches on surface model. *)
let score_option (state : state) ~spot ~strike ~tte ~market_iv : float option =
  match state.config.surface_model with
  | SVI ->
    Option.bind state.surface ~f:(fun p ->
      score_option_svi p ~spot ~strike ~tte ~market_iv)
  | SABR ->
    Option.bind state.sabr_surface ~f:(fun p ->
      score_option_sabr p ~spot ~strike ~tte ~rate:state.config.rate ~market_iv)
  | Heston ->
    Option.bind state.heston_surface ~f:(fun p ->
      score_option_heston p ~spot ~strike ~tte ~rate:state.config.rate ~market_iv)
  | Rough_heston ->
    Option.bind state.rough_heston_surface ~f:(fun p ->
      score_option_rough_heston p ~spot ~strike ~tte ~rate:state.config.rate ~market_iv)

(** Compute Black-Scholes delta for an option. *)
let option_delta
  ~(spot : float)
  ~(strike : float)
  ~(tte : float)
  ~(vol : float)
  ~(rate : float)
  ~(option_type : option_type)
  : float
  =
  let params =
    Sibyl_pricing.Black_scholes.{ spot; strike; tte; vol; rate; option_type }
  in
  match Sibyl_pricing.Black_scholes.greeks params with
  | Ok g -> g.delta
  | Error _ -> 0.0

(** Generate entry/exit signals from current state and orderbooks.

    Entry: |z| > entry_z → buy underpriced (z < -entry_z) or sell overpriced (z > entry_z).
    Exit:  |z| < exit_z  → close existing position.
    Each entry signal is paired with a delta-hedge leg on the configured perp. *)
let generate_signals
  (state : state)
  (orderbooks : orderbook list)
  : Strategy_intf.signal list
  =
  (* Check if the appropriate surface is fitted *)
  let has_surface = match state.config.surface_model with
    | SVI -> Option.is_some state.surface
    | SABR -> Option.is_some state.sabr_surface
    | Heston -> Option.is_some state.heston_surface
    | Rough_heston -> Option.is_some state.rough_heston_surface
  in
  if not has_surface then []
  else
    let cfg = state.config in
    let spot = state.spot_price in
    let signals = ref [] in
    let count = ref 0 in
    List.iter orderbooks ~f:(fun ob ->
      if !count >= cfg.max_lots then ()
      else
        match ob.instrument with
        | Option o ->
          let strike = Float.of_int o.strike_cents /. 100.0 in
          let tte = Portfolio.tte_years o.expiry in
          let market_price =
            match mid_price_cents ob with
            | Some c -> Float.of_int c /. 100.0
            | None -> 0.0
          in
          if Float.(market_price <= 0.0) then ()
          else
            let market_iv =
              Sibyl_pricing.Black_scholes.implied_vol
                ~spot ~strike ~tte ~rate:cfg.rate
                ~option_type:o.option_type ~market_price ()
            in
            (match market_iv with
             | None -> ()
             | Some iv ->
               (match score_option state ~spot ~strike ~tte ~market_iv:iv with
                | None -> ()
                | Some z ->
                  (* Check for exit signals on existing positions *)
                  let has_pos =
                    List.exists state.positions ~f:(fun vp ->
                      [%compare.equal: instrument] vp.instrument ob.instrument)
                  in
                  if has_pos && Float.(Float.abs z < cfg.exit_z)
                  then (
                    (* Exit: close existing position *)
                    let vp =
                      List.find_exn state.positions ~f:(fun vp ->
                        [%compare.equal: instrument] vp.instrument ob.instrument)
                    in
                    let exit_side = if vp.quantity > 0 then Sell else Buy in
                    let price_cents =
                      match exit_side with
                      | Sell ->
                        (match ob.bids with b :: _ -> b.price_cents | [] -> 0)
                      | Buy ->
                        (match ob.asks with a :: _ -> a.price_cents | [] -> 0)
                    in
                    if price_cents > 0
                    then (
                      signals :=
                        { Strategy_intf.instrument = ob.instrument
                        ; side = exit_side
                        ; price_cents
                        ; quantity = Int.abs vp.quantity
                        ; reason =
                            sprintf "vol_arb_exit: z=%.3f, closing %d lots" z
                              (Int.abs vp.quantity)
                        }
                        :: !signals;
                      Int.incr count))
                  else if (not has_pos) && Float.(Float.abs z > cfg.entry_z)
                  then (
                    (* Entry: buy underpriced vol (z < 0) or sell overpriced (z > 0) *)
                    let entry_side = if Float.(z < 0.0) then Buy else Sell in
                    let price_cents =
                      match entry_side with
                      | Buy ->
                        (match ob.asks with a :: _ -> a.price_cents | [] -> 0)
                      | Sell ->
                        (match ob.bids with b :: _ -> b.price_cents | [] -> 0)
                    in
                    if price_cents > 0
                    then (
                      let qty = 1 in
                      (* Check that we have capacity for both entry AND hedge
                         before emitting either, to avoid naked delta exposure *)
                      let needs_slots = 1 in  (* entry uses 1 slot *)
                      let hedge_slots =
                        let delta =
                          option_delta ~spot ~strike ~tte ~vol:iv ~rate:cfg.rate
                            ~option_type:o.option_type
                        in
                        let hedge_qty_f =
                          Float.abs delta *. Float.of_int qty
                        in
                        let hedge_qty =
                          Float.to_int (Float.round_up hedge_qty_f)
                        in
                        if hedge_qty > 0 then 1 else 0
                      in
                      if !count + needs_slots + hedge_slots > cfg.max_lots
                      then ()  (* Skip: not enough capacity for entry + hedge *)
                      else (
                      signals :=
                        { Strategy_intf.instrument = ob.instrument
                        ; side = entry_side
                        ; price_cents
                        ; quantity = qty
                        ; reason =
                            sprintf "vol_arb_entry: z=%.3f, %s %d lot"
                              z
                              (match entry_side with Buy -> "BUY" | Sell -> "SELL")
                              qty
                        }
                        :: !signals;
                      Int.incr count;
                      (* Delta hedge leg — capacity already checked above *)
                      let delta =
                        option_delta ~spot ~strike ~tte ~vol:iv ~rate:cfg.rate
                          ~option_type:o.option_type
                      in
                      let hedge_qty_f =
                        Float.abs delta *. Float.of_int qty
                      in
                      let hedge_qty =
                        Float.to_int (Float.round_up hedge_qty_f)
                      in
                      if hedge_qty > 0
                      then (
                        let hedge_side =
                          match entry_side with
                          | Buy -> (* long option → positive delta → sell hedge *)
                            if Float.(delta > 0.0) then Sell else Buy
                          | Sell -> (* short option → negative delta → buy hedge *)
                            if Float.(delta > 0.0) then Buy else Sell
                        in
                        signals :=
                          { Strategy_intf.instrument = cfg.instrument
                          ; side = hedge_side
                          ; price_cents =
                              (* Use spot as hedge price estimate *)
                              Float.to_int (spot *. 100.0)
                          ; quantity = hedge_qty
                          ; reason =
                              sprintf "vol_arb_hedge: delta=%.4f, %s %d"
                                delta
                                (match hedge_side with
                                 | Buy -> "BUY"
                                 | Sell -> "SELL")
                                hedge_qty
                          }
                          :: !signals;
                        Int.incr count)))
                  else ())))

        | _ -> ());
    List.rev !signals

(** Process a tick: update spot, refit surface periodically, generate signals. *)
let on_tick (state : state) (orderbooks : orderbook list) : Strategy_intf.signal list * state =
  (* Update spot price from first perp orderbook *)
  let spot_price =
    List.find_map orderbooks ~f:(fun ob ->
      match ob.instrument with
      | Future { expiry = Perpetual; _ } ->
        (match mid_price_cents ob with
         | Some mid -> Some (Float.of_int mid /. 100.0)
         | None -> None)
      | _ -> None)
    |> Option.value ~default:state.spot_price
  in
  let ticks_since_fit = state.ticks_since_fit + 1 in
  (* Refit surface if enough ticks have elapsed *)
  let surface, sabr_surface, heston_surface, rough_heston_surface =
    if ticks_since_fit >= state.config.refit_ticks
    then
      let points =
        extract_vol_points orderbooks ~spot:spot_price ~rate:state.config.rate
      in
      match state.config.surface_model with
      | SVI ->
        let svi = match Sibyl_pricing.Vol_surface.fit points ~spot:spot_price with
          | Some p -> Some p
          | None -> state.surface
        in
        svi, state.sabr_surface, state.heston_surface, state.rough_heston_surface
      | SABR ->
        let sabr = match Sibyl_pricing.Sabr.calibrate points ~spot:spot_price ~rate:state.config.rate with
          | Some p -> Some p
          | None -> state.sabr_surface
        in
        state.surface, sabr, state.heston_surface, state.rough_heston_surface
      | Heston ->
        let heston = match Sibyl_pricing.Heston.calibrate points ~spot:spot_price ~rate:state.config.rate with
          | Some p -> Some p
          | None -> state.heston_surface
        in
        state.surface, state.sabr_surface, heston, state.rough_heston_surface
      | Rough_heston ->
        let rh = match Sibyl_pricing.Rough_heston.calibrate points ~spot:spot_price ~rate:state.config.rate with
          | Some p -> Some p
          | None -> state.rough_heston_surface
        in
        state.surface, state.sabr_surface, state.heston_surface, rh
    else state.surface, state.sabr_surface, state.heston_surface, state.rough_heston_surface
  in
  let ticks_since_fit =
    if ticks_since_fit >= state.config.refit_ticks then 0 else ticks_since_fit
  in
  let state = { state with surface; sabr_surface; heston_surface; rough_heston_surface; ticks_since_fit; spot_price } in
  let signals = generate_signals state orderbooks in
  (signals, state)

(** Process a fill — update positions list. *)
let on_fill (state : state) (fill : fill) : state =
  let signed_qty = fill.quantity * side_sign fill.side in
  let found = ref false in
  let positions =
    List.filter_map state.positions ~f:(fun vp ->
      if [%compare.equal: instrument] vp.instrument fill.instrument
      then (
        found := true;
        let new_qty = vp.quantity + signed_qty in
        if new_qty = 0 then None
        else Some { vp with quantity = new_qty })
      else Some vp)
  in
  let positions =
    if !found
    then positions
    else { instrument = fill.instrument; quantity = signed_qty } :: positions
  in
  { state with positions }

(** Compute aggregate z-score summary across all options vs fitted surface. *)
let compute_vol_arb_summary (state : state) (orderbooks : orderbook list)
  : Strategy_intf.vol_arb_summary option
  =
  let has_surface = match state.config.surface_model with
    | SVI -> Option.is_some state.surface
    | SABR -> Option.is_some state.sabr_surface
    | Heston -> Option.is_some state.heston_surface
    | Rough_heston -> Option.is_some state.rough_heston_surface
  in
  if not has_surface then None
  else
    let spot = state.spot_price in
    let rate = state.config.rate in
    let zscores =
      List.filter_map orderbooks ~f:(fun ob ->
        match ob.instrument with
        | Option o ->
          let strike = Float.of_int o.strike_cents /. 100.0 in
          let tte = Portfolio.tte_years o.expiry in
          (match mid_price_cents ob with
           | None -> None
           | Some mc ->
             let mp = Float.of_int mc /. 100.0 in
             if Float.(mp <= 0.0) then None
             else
               let iv =
                 Sibyl_pricing.Black_scholes.implied_vol
                   ~spot ~strike ~tte ~rate
                   ~option_type:o.option_type ~market_price:mp ()
               in
               Option.bind iv ~f:(fun market_iv ->
                 score_option state ~spot ~strike ~tte ~market_iv))
        | _ -> None)
    in
    (match zscores with
     | [] -> None
     | zs ->
       let n = Float.of_int (List.length zs) in
       let mean_abs = List.fold zs ~init:0.0 ~f:(fun a z -> a +. Float.abs z) /. n in
       let net = List.fold zs ~init:0.0 ~f:(fun a z -> a +. z) /. n in
       let expiries =
         List.filter_map orderbooks ~f:(fun ob ->
           match ob.instrument with Option o -> Some o.expiry | _ -> None)
         |> List.dedup_and_sort ~compare:Date.compare
       in
       Some { Strategy_intf.mean_zscore = mean_abs
            ; net_skew = net
            ; n_expiries = List.length expiries
            })

(** Strategy name for logging. *)
let name = "vol_arb"

(** Create a strategy record with encapsulated state.
    Vol arb needs the full orderbook list (options chain + perp). *)
let create_strategy
  ~(config : config)
  ~(spot_price : float)
  : Strategy_intf.strategy
  =
  let state = ref (create config ~spot_price) in
  let last_obs = ref [] in
  { Strategy_intf.name
  ; on_tick = (fun orderbooks regime ->
      last_obs := orderbooks;
      (* Apply regime adaptation to entry_z *)
      let adapted_config = match regime with
        | None -> !state.config
        | Some rs ->
          let a = Regime_adapter.adapt rs in
          { !state.config with entry_z = config.entry_z *. a.entry_z_mult }
      in
      let adapted_state = { !state with config = adapted_config } in
      let signals, new_state = on_tick adapted_state orderbooks in
      state := { new_state with config };  (* restore original config *)
      signals)
  ; on_fill = (fun fill ->
      state := on_fill !state fill)
  ; portfolio_greeks = (fun () ->
      (* Vol arb doesn't maintain a Portfolio.t — return zero *)
      Sibyl_contract.Greeks.zero)
  ; get_vol_arb_status = Some (fun () -> compute_vol_arb_summary !state !last_obs)
  }
