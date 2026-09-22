(** Deep hedging strategy — learned neural hedge policy under market frictions.

    Bühler et al. (2019): replaces analytical BS delta with a neural network
    that minimizes CVaR(hedge P&L) including transaction costs, discrete
    rebalancing, and market regime.

    Architecture:
    - 8 features per tick (log-return, IV, TTE, hedge ratio, gamma, vega, regime, spread)
    - Sliding window of [window_size] ticks → flattened to 8 * window_size inputs
    - MLP output in [-1, 1] via tanh → scaled by max_hedge_lots → target position
    - Signal generated when |target - current| >= 1 lot

    Fallback: when NN weights unavailable, degrades to analytical delta hedge
    (identical to Delta_hedge.on_tick). *)

open! Core
open Sibyl_contract.Instrument

(** Deep hedger configuration. *)
type config =
  { hedge_instrument : instrument  (** The future/perp used for hedging *)
  ; max_hedge_lots : int           (** Max contracts per hedge order *)
  ; rate : float                   (** Risk-free rate for BS Greeks *)
  ; vol_override : float option    (** Fixed vol assumption (None = 0.50 default) *)
  ; weights_path : string          (** Path to NN weights JSON *)
  ; normalizer_path : string       (** Path to feature normalizer JSON *)
  ; window_size : int              (** Number of ticks in sliding window *)
  ; cost_bps : float               (** Transaction cost in basis points (for feature) *)
  ; fallback_tolerance : float     (** Delta tolerance when in fallback mode *)
  ; rebalance_interval_s : float   (** Min seconds between hedge signals *)
  }

(** Per-tick feature vector — 8 features matching Python trainer format. *)
type tick_features =
  { log_return : float       (** ln(S_t / S_initial) *)
  ; implied_vol : float      (** ATM IV estimate *)
  ; tte_fraction : float     (** remaining_tte / initial_tte *)
  ; hedge_ratio : float      (** net_delta / max_hedge_lots *)
  ; gamma : float            (** portfolio gamma, clipped *)
  ; vega : float             (** portfolio vega, normalized *)
  ; regime_indicator : float (** {0,1,2} / 2.0 *)
  ; spread : float           (** (ask-bid) / mid *)
  }

(** Strategy state. *)
type state =
  { portfolio : Portfolio.t
  ; config : config
  ; mutable spot_price : float
  ; mutable initial_spot : float
  ; mutable last_hedge_time : Time_ns.t
  ; mutable position_entry_time : Time_ns.t       (** when first position opened *)
  ; mutable feature_window : tick_features list   (** most recent first, capped *)
  ; nn : Sibyl_nn.Nn_inference.t option           (** None = fallback mode *)
  ; normalizer : Sibyl_nn.Nn_inference.normalizer option
  ; mutable initial_tte : float option
  }

let name = "deep_hedger"

(* ── Feature extraction ───────────────────────── *)

(** Extract 8 features from current market state. *)
let compute_features
    ~(spot_price : float)
    ~(initial_spot : float)
    ~(vol : float)
    ~(tte_fraction : float)
    ~(net_delta : float)
    ~(max_lots : int)
    ~(gamma : float)
    ~(vega : float)
    ~(regime : Regime.regime_state option)
    ~(ob : orderbook)
  : tick_features =
  let log_return =
    if Float.(initial_spot > 0.0) then Float.log (spot_price /. initial_spot)
    else 0.0
  in
  let regime_indicator = match regime with
    | None -> 0.5
    | Some rs -> Float.of_int (Regime.int_of_direction rs.direction) /. 2.0
  in
  let spread = match mid_price_cents ob with
    | None -> 0.001
    | Some mid ->
      let best_ask = match ob.asks with a :: _ -> a.price_cents | [] -> mid in
      let best_bid = match ob.bids with b :: _ -> b.price_cents | [] -> mid in
      let mid_f = Float.of_int mid in
      if Float.(mid_f > 0.0)
      then Float.of_int (best_ask - best_bid) /. mid_f
      else 0.001
  in
  { log_return
  ; implied_vol = vol
  ; tte_fraction
  ; hedge_ratio =
      if max_lots > 0 then net_delta /. Float.of_int max_lots
      else 0.0
  ; gamma = Float.clamp_exn gamma ~min:(-10.0) ~max:10.0
  ; vega = Float.clamp_exn (vega /. 1e5) ~min:(-10.0) ~max:10.0
  ; regime_indicator
  ; spread
  }

(** Flatten feature window into a float array (8 * window_size).
    Zero-pads if window has fewer ticks than window_size. *)
let flatten_window (window : tick_features list) (window_size : int) : float array =
  let n_features = 8 in
  let out = Array.create ~len:(n_features * window_size) 0.0 in
  (* Window is most-recent-first; slot 0 = most recent *)
  List.iteri window ~f:(fun i tf ->
    if i < window_size then begin
      let offset = i * n_features in
      out.(offset)     <- tf.log_return;
      out.(offset + 1) <- tf.implied_vol;
      out.(offset + 2) <- tf.tte_fraction;
      out.(offset + 3) <- tf.hedge_ratio;
      out.(offset + 4) <- tf.gamma;
      out.(offset + 5) <- tf.vega;
      out.(offset + 6) <- tf.regime_indicator;
      out.(offset + 7) <- tf.spread
    end);
  out

(* ── State management ─────────────────────────── *)

(** Create initial state from config and existing positions. *)
let create (config : config) ~(positions : position list) ~(spot_price : float) : state =
  let portfolio =
    Portfolio.from_positions positions
      ~spot_price ~vol_override:config.vol_override ~rate:config.rate
  in
  (* Load NN weights — graceful failure → fallback mode *)
  let nn = match Sibyl_nn.Nn_inference.load config.weights_path with
    | Ok net -> Some net
    | Error _ -> None
  in
  let normalizer = match Sibyl_nn.Nn_inference.load_normalizer config.normalizer_path with
    | Ok norm -> Some norm
    | Error _ -> None
  in
  { portfolio
  ; config
  ; spot_price
  ; initial_spot = spot_price
  ; last_hedge_time = Time_ns.now ()
  ; position_entry_time = Time_ns.now ()  (* reset when first position opens *)
  ; feature_window = []
  ; nn
  ; normalizer
  ; initial_tte = None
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

(* ── Analytical fallback (identical to Delta_hedge) ── *)

let fallback_on_tick (state : state) (ob : orderbook) tolerance
  : Strategy_intf.signal list * state =
  if not (Portfolio.needs_hedge state.portfolio ~tolerance)
  then ([], state)
  else
    let net_delta = state.portfolio.net_delta in
    let side = if Float.(net_delta > 0.0) then Sell else Buy in
    let raw_lots = Delta_hedge.lots_for_delta
      ~instrument:state.config.hedge_instrument ~delta:net_delta in
    let quantity = Int.min raw_lots state.config.max_hedge_lots in
    if quantity <= 0
    then ([], state)
    else
      let price_cents =
        match side with
        | Buy ->
          (match ob.asks with a :: _ -> a.price_cents
           | [] -> Float.to_int (state.spot_price *. 100.0))
        | Sell ->
          (match ob.bids with b :: _ -> b.price_cents
           | [] -> Float.to_int (state.spot_price *. 100.0))
      in
      let reason =
        sprintf "deep_hedger_fallback: net_delta=%.4f, hedging %d lots %s"
          net_delta quantity
          (match side with Buy -> "BUY" | Sell -> "SELL")
      in
      let signal : Strategy_intf.signal =
        { instrument = state.config.hedge_instrument
        ; side; price_cents; quantity; reason }
      in
      state.last_hedge_time <- Time_ns.now ();
      ([ signal ], state)

(* ── NN-based hedging ─────────────────────────── *)

let nn_on_tick (state : state) (ob : orderbook) (net : Sibyl_nn.Nn_inference.t)
    (_regime : Regime.regime_state option) : Strategy_intf.signal list * state =
  (* Feature window already updated in on_tick *)
  let window = state.feature_window in
  (* Flatten and normalize *)
  let input = flatten_window window state.config.window_size in
  let input = match state.normalizer with
    | Some norm -> Sibyl_nn.Nn_inference.normalize norm input
    | None -> input
  in
  (* Forward pass → tanh output in [-1, 1] *)
  let raw_output = Sibyl_nn.Nn_inference.forward_scalar net input in
  (* Scale to target position in lots *)
  let target_lots = raw_output *. Float.of_int state.config.max_hedge_lots in
  let current_delta = state.portfolio.net_delta in
  let delta_lots = target_lots -. current_delta in
  (* Generate signal only if change >= 1 lot *)
  if Float.(Float.abs delta_lots < 1.0)
  then ([], state)
  else
    let side = if Float.(delta_lots > 0.0) then Buy else Sell in
    let quantity = Int.min
      (Float.to_int (Float.round_up (Float.abs delta_lots)))
      state.config.max_hedge_lots
    in
    let price_cents =
      match side with
      | Buy ->
        (match ob.asks with a :: _ -> a.price_cents
         | [] -> Float.to_int (state.spot_price *. 100.0))
      | Sell ->
        (match ob.bids with b :: _ -> b.price_cents
         | [] -> Float.to_int (state.spot_price *. 100.0))
    in
    let reason =
      sprintf "deep_hedger_nn: target=%.2f, current=%.2f, delta=%.2f lots %s"
        target_lots current_delta delta_lots
        (match side with Buy -> "BUY" | Sell -> "SELL")
    in
    let signal : Strategy_intf.signal =
      { instrument = state.config.hedge_instrument
      ; side; price_cents; quantity; reason }
    in
    state.last_hedge_time <- Time_ns.now ();
    ([ signal ], state)

(* ── Main on_tick dispatch ────────────────────── *)

let on_tick (state : state) (ob : orderbook) (regime : Regime.regime_state option)
  : Strategy_intf.signal list * state =
  (* Update spot price from orderbook mid-price if available *)
  let state =
    match mid_price_cents ob with
    | Some mid ->
      let spot = Float.of_int mid /. 100.0 in
      if Float.(state.initial_spot <= 0.0)
      then begin state.initial_spot <- spot; update_spot state ~spot_price:spot end
      else update_spot state ~spot_price:spot
    | None -> state
  in
  (* Update feature window on every tick (used by both NN and fallback paths) *)
  let vol = Option.value state.config.vol_override ~default:0.50 in
  let tte_fraction = match state.initial_tte with
    | None -> 1.0
    | Some tte0 ->
      let elapsed = Time_ns.diff (Time_ns.now ()) state.position_entry_time in
      let elapsed_yrs = Time_ns.Span.to_sec elapsed /. (365.25 *. 86400.0) in
      Float.max 0.01 (1.0 -. elapsed_yrs /. Float.max tte0 0.001)
  in
  let features = compute_features
    ~spot_price:state.spot_price ~initial_spot:state.initial_spot
    ~vol ~tte_fraction
    ~net_delta:state.portfolio.net_delta
    ~max_lots:state.config.max_hedge_lots
    ~gamma:state.portfolio.aggregate.gamma
    ~vega:state.portfolio.aggregate.vega
    ~regime ~ob
  in
  let window = features :: state.feature_window in
  let window = List.take window state.config.window_size in
  state.feature_window <- window;
  (* Rebalance cooldown only applies to NN path (prevents unbounded signal frequency).
     Analytical fallback always fires when delta exceeds tolerance — safety hedge. *)
  let now = Time_ns.now () in
  let elapsed_s =
    Time_ns.Span.to_sec (Time_ns.diff now state.last_hedge_time)
  in
  match state.nn with
  | Some net ->
    if Float.(elapsed_s < state.config.rebalance_interval_s)
    then ([], state)  (* NN cooldown not elapsed — skip *)
    else nn_on_tick state ob net regime
  | None ->
    (* Analytical fallback — always allowed, no cooldown (safety hedge) *)
    let tolerance = match regime with
      | None -> state.config.fallback_tolerance
      | Some rs ->
        let a = Regime_adapter.adapt rs in
        state.config.fallback_tolerance *. a.tolerance_mult
    in
    fallback_on_tick state ob tolerance

(** Process a fill — update portfolio with the new position.

    Also seeds [initial_tte] from the first option fill's time-to-expiry,
    so the NN hedger's tte_fraction feature actually decays from 1.0 as
    the position ages. Previously initial_tte stayed None forever and
    tte_fraction was frozen at 1.0, effectively removing time-decay
    information from the NN input. *)
let on_fill (state : state) (fill : fill) : state =
  let portfolio =
    Portfolio.apply_fill state.portfolio fill
      ~spot_price:state.spot_price ~rate:state.config.rate
  in
  (* Seed initial_tte from this fill if not already set and the fill is an option. *)
  (match state.initial_tte, fill.instrument with
   | None, Option opt ->
     let today = Date.today ~zone:Time_float.Zone.utc in
     let days_to_expiry = Date.diff opt.expiry today in
     let tte = Float.max 0.001 (Float.of_int days_to_expiry /. 365.25) in
     state.initial_tte <- Some tte;
     state.position_entry_time <- Time_ns.now ()
   | _ -> ());
  { state with portfolio }

(** Create a strategy record with encapsulated state.
    The returned closures capture a mutable ref to deep hedger state. *)
let create_strategy
  ~(config : config)
  ~(positions : position list)
  ~(spot_price : float)
  : Strategy_intf.strategy
  =
  let state = ref (create config ~positions ~spot_price) in
  { Strategy_intf.name
  ; on_tick = (fun orderbooks regime ->
      let ob_opt = List.find orderbooks ~f:(fun ob ->
        [%compare.equal: instrument] ob.instrument config.hedge_instrument) in
      match ob_opt with
      | None -> []
      | Some ob ->
        let signals, new_state = on_tick !state ob regime in
        state := new_state;
        signals)
  ; on_fill = (fun fill ->
      state := on_fill !state fill)
  ; portfolio_greeks = (fun () ->
      (!state).portfolio.aggregate)
  ; get_vol_arb_status = None
  }
