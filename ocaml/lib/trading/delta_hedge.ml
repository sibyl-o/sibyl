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

(** Delta hedge configuration. *)
type config =
  { tolerance : float          (** |net_delta| threshold to trigger hedge *)
  ; hedge_instrument : instrument  (** The future/perp used for hedging *)
  ; max_hedge_lots : int       (** Max contracts per hedge order *)
  ; rate : float               (** Risk-free rate for BS Greeks *)
  ; vol_override : float option  (** Fixed vol assumption (None = 0.50 default) *)
  ; use_whalley_wilmott : bool (** Use dynamic bandwidth from W-W formula *)
  ; transaction_cost : float   (** Proportional cost, e.g. 0.001 = 10bps *)
  ; risk_aversion : float      (** Risk aversion for W-W bandwidth *)
  }

(** Strategy state — carries portfolio and config. *)
type state =
  { portfolio : Portfolio.t
  ; config : config
  ; mutable spot_price : float
  ; mutable last_hedge_time : Time_ns.t
  }

(** Create initial state from config and existing positions. *)
let create (config : config) ~(positions : position list) ~(spot_price : float) : state =
  let portfolio =
    Portfolio.from_positions positions
      ~spot_price ~vol_override:config.vol_override ~rate:config.rate
  in
  { portfolio
  ; config
  ; spot_price
  ; last_hedge_time = Time_ns.epoch
  }

(** Update spot price and recompute portfolio Greeks. *)
let update_spot (state : state) ~(spot_price : float) : state =
  state.spot_price <- spot_price;
  let positions =
    List.map state.portfolio.positions ~f:(fun pg -> pg.position)
  in
  let portfolio =
    Portfolio.from_positions positions
      ~spot_price ~vol_override:state.config.vol_override ~rate:state.config.rate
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
    Float.(numerator /. denominator ** (1.0 /. 3.0))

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
  if not (Portfolio.needs_hedge state.portfolio ~tolerance:effective_tolerance)
  then ([], state)
  else
    let net_delta = state.portfolio.net_delta in
    (* Determine hedge direction: positive delta → sell, negative → buy *)
    let side = if Float.(net_delta > 0.0) then Sell else Buy in
    let abs_delta = Float.abs net_delta in
    let raw_lots = Float.to_int (Float.round_up abs_delta) in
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
  : Strategy_intf.strategy
  =
  let state = ref (create config ~positions ~spot_price) in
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
