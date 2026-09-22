(** Delta hedging strategy — maintain delta-neutral portfolio.

    Algorithm:
    1. Recompute portfolio Greeks from positions + current spot price
    2. If |net_delta| > tolerance → generate hedge signal
    3. net_delta > 0 → sell perp; net_delta < 0 → buy perp
    4. Size = min(ceil(|net_delta|), max_hedge_lots)
    5. Price at best bid/ask from orderbook

    This is a first-order hedge (delta only). Gamma hedging is Phase 5+. *)

open! Core
open Sibyl_contract.Instrument

(** Hedge vol selection: Sinclair (2013) three-volatility framework.
    - Implied: use market IV (or default 0.50 if unavailable)
    - Model: use a fixed model vol for Greeks
    - Blended: weight × market_IV + (1 − weight) × 0.50 *)
type hedge_vol_source =
  | Implied
  | Model of float
  | Blended of { implied_weight : float }

(** Delta convention for hedging.
    - BS_delta: standard Black-Scholes delta
    - Sticky_strike: vol fixed at current strike (same as BS_delta)
    - Sticky_moneyness: Bergomi (2005) dC/dS + dC/dσ · dσ/dS from SVI *)
type delta_convention =
  | BS_delta
  | Sticky_strike
  | Sticky_moneyness

(** Delta hedge configuration. *)
type config =
  { tolerance : float          (** |net_delta| threshold to trigger hedge *)
  ; hedge_instrument : instrument  (** The future/perp used for hedging *)
  ; max_hedge_lots : int       (** Max contracts per hedge order *)
  ; rate : float               (** Risk-free rate for BS Greeks *)
  ; hedge_vol : hedge_vol_source  (** Vol source for Greeks computation *)
  ; use_whalley_wilmott : bool (** Use dynamic bandwidth from W-W formula *)
  ; transaction_cost : float   (** Proportional cost, e.g. 0.001 = 10bps *)
  ; risk_aversion : float      (** Risk aversion for W-W bandwidth *)
  ; delta_convention : delta_convention  (** Delta computation convention *)
  }

(** Strategy state — carries portfolio and config. *)
type state =
  { portfolio : Portfolio.t
  ; config : config
  ; mutable spot_price : float
  ; mutable last_hedge_time : Time_ns.t
  ; svi_params : Sibyl_pricing.Vol_surface.params option
  }

(** Resolve hedge vol source to a [float option] for Portfolio.
    [market_iv] comes from IPC or orderbook (None if unavailable). *)
let resolve_hedge_vol (source : hedge_vol_source) ~(market_iv : float option) : float option =
  match source with
  | Implied -> market_iv
  | Model v -> Some v
  | Blended { implied_weight } ->
    let iv = Option.value market_iv ~default:0.50 in
    Some (implied_weight *. iv +. (1.0 -. implied_weight) *. 0.50)

(** Skew-adjusted delta: Bergomi (2005) sticky-moneyness correction.
    delta_adj = bs_delta + vega × dσ/dS
    where dσ/dS = -dw/dk / (2σSτ), since SVI w = σ²τ. *)
let skew_adjusted_delta ~(bs_delta : float) ~(vega : float)
    ~(spot : float) ~(svi : Sibyl_pricing.Vol_surface.params) ~(strike : float) ~(tau : float) : float =
  let k = Float.log (strike /. spot) in
  let w = Sibyl_pricing.Vol_surface.total_variance svi k in
  if Float.(w <= 0.0) || Float.(tau <= 0.0) then bs_delta
  else
    let sigma = Float.sqrt (w /. tau) in
    let dw_dk = Sibyl_pricing.Vol_surface.total_variance_slope svi k in
    let dsigma_ds = Float.neg dw_dk /. (2.0 *. sigma *. spot *. tau) in
    bs_delta +. vega *. dsigma_ds

(** Create initial state from config and existing positions. *)
let create (config : config) ~(positions : position list) ~(spot_price : float)
    ?(svi_params : Sibyl_pricing.Vol_surface.params option) () : state =
  let vol_override = resolve_hedge_vol config.hedge_vol ~market_iv:None in
  let portfolio =
    Portfolio.from_positions positions
      ~spot_price ~vol_override ~rate:config.rate
  in
  { portfolio
  ; config
  ; spot_price
  ; last_hedge_time = Time_ns.epoch
  ; svi_params
  }

(** Update spot price and recompute portfolio Greeks. *)
let update_spot (state : state) ~(spot_price : float) : state =
  state.spot_price <- spot_price;
  let positions =
    List.map state.portfolio.positions ~f:(fun pg -> pg.position)
  in
  let vol_override = resolve_hedge_vol state.config.hedge_vol ~market_iv:None in
  let portfolio =
    Portfolio.from_positions positions
      ~spot_price ~vol_override ~rate:state.config.rate
  in
  { state with portfolio }

(** Whalley-Wilmott (1997) no-rebalance bandwidth.
    w = (3cGS / 2a)^(1/3) where c=cost, G=gamma, S=spot, a=risk_aversion. *)
let whalley_wilmott_bandwidth ~(cost : float) ~(gamma : float) ~(spot : float) ~(risk_aversion : float) : float =
  if Float.(cost <= 0.0 || gamma <= 0.0 || spot <= 0.0 || risk_aversion <= 0.0)
  then 0.0
  else
    let numerator = 3.0 *. cost *. gamma *. spot in
    let denominator = 2.0 *. risk_aversion in
    Float.((numerator /. denominator) ** (1.0 /. 3.0))

(** Convert underlying-unit delta to linear future/share lots.

    Rounds to NEAREST, not up. Ceiling reads as the conservative choice and is
    not: at multiplier 50 a 50.5-share exposure buys two lots — 100 shares —
    leaving a residual of −49.5, larger than the exposure it was hedging and
    pointed the other way. Nearest bounds the residual by multiplier/2 with a
    symmetric sign, and drops sub-half-lot crumbs instead of turning 1e-15 of
    delta into a lot.

    On churn: EVERY rounding rule re-trades when delta wanders across its own
    boundary, and with `tolerance = 0` these paths bypass the Whalley–Wilmott
    band that exists in this module to damp exactly that — so the band, not the
    rounding rule, is what stops oscillation. What ceiling adds is that its
    boundary sits where the residual also flips sign, so each re-trade crosses
    from one side of flat to the other rather than settling near it.

    This is a deliberate policy choice, not an accuracy detail: ceiling
    guarantees the hedge is at least the absolute exposure — it does not
    minimise residual RISK, and for a fractional lot it reverses the residual's
    sign. "Never under-hedge" is not free when a lot is coarse
    relative to the exposure. To retain directional exposure on purpose, widen
    `tolerance` or use floor — both leave the residual on the SAME side as the
    position, which ceiling does not.

    Saturating before `Float.to_int` is load-bearing now that per-unit Greeks
    are no longer clamped: OCaml's float→int is undefined outside int range and
    yields −1 at ≥1e19, which `Int.min` then carries into a non-positive
    quantity — that is, NO hedge at all on the largest book. The cap sits far
    above `max_hedge_lots`, which remains the real bound.

    An invalid multiplier cannot produce an executable hedge. *)
let lots_for_delta ~(instrument : instrument) ~(delta : float) : int =
  let multiplier = match instrument with Future f -> f.multiplier | _ -> 1 in
  if multiplier <= 0 || not (Float.is_finite delta) then 0
  else
    let lots = Float.round_nearest (Float.abs delta /. Float.of_int multiplier) in
    Float.to_int (Float.min lots 1e9)

(** Generate hedge signals from current portfolio state.
    Returns signals and updated state. *)
let on_tick (state : state) (ob : orderbook) : Strategy_intf.signal list * state =
  (* Update spot price from orderbook mid-price if available *)
  let state =
    match mid_price_cents ob with
    | Some mid ->
      let spot = Float.of_int mid /. 100.0 in
      update_spot state ~spot_price:spot
    | None -> state
  in
  (* Compute effective tolerance: static or Whalley-Wilmott dynamic *)
  let effective_tolerance =
    if state.config.use_whalley_wilmott then
      let gamma = Float.abs state.portfolio.aggregate.gamma in
      let ww = whalley_wilmott_bandwidth
        ~cost:state.config.transaction_cost
        ~gamma ~spot:state.spot_price
        ~risk_aversion:state.config.risk_aversion
      in
      (* Floor at static tolerance to prevent overly loose bandwidth *)
      Float.max ww state.config.tolerance
    else
      state.config.tolerance
  in
  (* Apply delta convention correction *)
  let adjusted_net_delta =
    match state.config.delta_convention, state.svi_params with
    | Sticky_moneyness, Some svi ->
      (* Sum skew-adjusted deltas across option positions *)
      List.fold state.portfolio.positions ~init:0.0 ~f:(fun acc pg ->
        let pos = pg.position in
        match pos.instrument with
        | Option { strike_cents; expiry; _ } ->
          let strike = Float.of_int strike_cents /. 100.0 in
          let today = Date.today ~zone:Time_float.Zone.utc in
          let days_to_expiry = Date.diff expiry today in
          let tau =
            if days_to_expiry <= 0 then 1.0 /. 365.0  (* floor: 1 day *)
            else Float.of_int days_to_expiry /. 365.0
          in
          let adj_delta = skew_adjusted_delta
            ~bs_delta:pg.greeks.delta ~vega:pg.greeks.vega
            ~spot:state.spot_price ~svi ~strike ~tau in
          (* Portfolio Greeks already include signed quantity and multiplier. *)
          acc +. adj_delta
        | _ -> acc +. pg.greeks.delta)
    | _ -> state.portfolio.net_delta
  in
  if Float.(Float.abs adjusted_net_delta <= effective_tolerance)
  then ([], state)
  else
    let net_delta = adjusted_net_delta in
    (* Determine hedge direction: positive delta → sell, negative → buy *)
    let side = if Float.(net_delta > 0.0) then Sell else Buy in
    let raw_lots = lots_for_delta
      ~instrument:state.config.hedge_instrument ~delta:net_delta in
    let quantity = Int.min raw_lots state.config.max_hedge_lots in
    if quantity <= 0
    then ([], state)
    else
      (* Price from orderbook: Buy at ask, Sell at bid *)
      let price_cents =
        match side with
        | Buy ->
          (match ob.asks with
           | a :: _ -> a.price_cents
           | [] -> Float.to_int (state.spot_price *. 100.0))
        | Sell ->
          (match ob.bids with
           | b :: _ -> b.price_cents
           | [] -> Float.to_int (state.spot_price *. 100.0))
      in
      let reason =
        sprintf "delta_hedge: net_delta=%.4f, hedging %d lots %s"
          net_delta quantity
          (match side with Buy -> "BUY" | Sell -> "SELL")
      in
      let signal : Strategy_intf.signal =
        { instrument = state.config.hedge_instrument
        ; side
        ; price_cents
        ; quantity
        ; reason
        }
      in
      state.last_hedge_time <- Time_ns.now ();
      ([ signal ], state)

(** Process a fill — update portfolio with the new position. *)
let on_fill (state : state) (fill : fill) : state =
  let portfolio =
    Portfolio.apply_fill state.portfolio fill
      ~spot_price:state.spot_price ~rate:state.config.rate
  in
  { state with portfolio }

(** Strategy name for logging. *)
let name = "delta_hedge"

(** Create a strategy record with encapsulated state.
    The returned closures capture a mutable ref to delta hedge state. *)
let create_strategy
  ~(config : config)
  ~(positions : position list)
  ~(spot_price : float)
  ?(svi_params : Sibyl_pricing.Vol_surface.params option)
  ()
  : Strategy_intf.strategy
  =
  let state = ref (create config ~positions ~spot_price ?svi_params ()) in
  { Strategy_intf.name
  ; on_tick = (fun orderbooks regime ->
      (* Delta hedge only cares about the hedge instrument's orderbook *)
      let ob_opt = List.find orderbooks ~f:(fun ob ->
        [%compare.equal: instrument] ob.instrument config.hedge_instrument) in
      match ob_opt with
      | None -> []
      | Some ob ->
        (* Apply regime adaptation to tolerance *)
        let adapted_tolerance = match regime with
          | None -> config.tolerance
          | Some rs ->
            let a = Regime_adapter.adapt rs in
            config.tolerance *. a.tolerance_mult
        in
        let adapted_config = { config with tolerance = adapted_tolerance } in
        let adapted_state = { !state with config = adapted_config } in
        let signals, new_state = on_tick adapted_state ob in
        state := { new_state with config };  (* restore original config *)
        signals)
  ; on_fill = (fun fill ->
      state := on_fill !state fill)
  ; portfolio_greeks = (fun () ->
      (!state).portfolio.aggregate)
  ; get_vol_arb_status = None
  }
