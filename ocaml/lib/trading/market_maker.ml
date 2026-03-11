(** Avellaneda-Stoikov optimal market making strategy.

    Generates two-sided quotes (bid + ask) with inventory-aware pricing.
    The reservation price adjusts for current inventory risk, and the
    optimal spread accounts for volatility, time horizon, and order
    arrival intensity.

    Reference: Avellaneda & Stoikov, "High-frequency trading in a limit
    order book", Quantitative Finance 8(3), 2008.

    Math:
    - Reservation price: r(s,q,t) = s - q·γ·σ²·τ
    - Optimal half-spread: δ/2 = (γ·σ²·τ + (2/γ)·ln(1 + γ/k)) / 2
    - Bid = r - δ/2, Ask = r + δ/2

    Where s = mid price, q = inventory, γ = risk aversion,
    σ = volatility, τ = fraction of session remaining, k = arrival intensity.

    Adverse selection monitoring widens spreads when too many fills move
    against us within the evaluation window. *)

open! Core
open Sibyl_contract.Instrument

(** Market maker configuration. *)
type config =
  { gamma : float                   (** Risk aversion parameter *)
  ; sigma : float                   (** Volatility estimate *)
  ; k : float                       (** Order arrival intensity *)
  ; horizon_s : float               (** Session horizon in seconds *)
  ; max_position : int              (** Hard inventory limit *)
  ; min_spread_cents : int          (** Spread floor in cents *)
  ; skew_factor : float             (** Linear inventory skew multiplier *)
  ; instrument : instrument         (** Instrument to quote *)
  ; refresh_threshold_pct : float   (** Requote threshold as fraction *)
  ; adverse_threshold_bps : float   (** Adverse fill threshold in bps *)
  ; adverse_eval_delay_s : float    (** Seconds before evaluating a fill *)
  ; adverse_spread_mult : float     (** Spread multiplier when adverse ratio high *)
  }
[@@deriving sexp]

(** A recorded fill for adverse selection tracking. *)
type fill_record =
  { timestamp : Time_ns.t
  ; side : side
  ; mid_at_fill_cents : int
  ; evaluated : bool
  }

(** Mutable strategy state. *)
type state =
  { config : config
  ; mutable inventory : int
  ; mutable mid_price_cents : int
  ; mutable session_start : Time_ns.t
  ; mutable recent_fills : fill_record list
  ; mutable adverse_count : int
  ; mutable total_evaluated : int
  ; mutable paused : bool
  }

(** Return default config for the given instrument. *)
let default_config_for_instrument (inst : instrument) : config =
  { gamma = 0.001
  ; sigma = 0.50
  ; k = 0.10
  ; horizon_s = 3600.0
  ; max_position = 10
  ; min_spread_cents = 1
  ; skew_factor = 0.50
  ; instrument = inst
  ; refresh_threshold_pct = 0.005
  ; adverse_threshold_bps = 30.0
  ; adverse_eval_delay_s = 5.0
  ; adverse_spread_mult = 1.5
  }

(** Create initial state from config. *)
let create (config : config) : state =
  { config
  ; inventory = 0
  ; mid_price_cents = 0
  ; session_start = Time_ns.epoch
  ; recent_fills = []
  ; adverse_count = 0
  ; total_evaluated = 0
  ; paused = false
  }

(** Fraction of session remaining, clamped to [0.001, 1.0]. *)
let time_remaining (state : state) : float =
  let now = Time_ns.now () in
  let elapsed_ns = Time_ns.diff now state.session_start in
  let elapsed_s = Time_ns.Span.to_sec elapsed_ns in
  let tau = (state.config.horizon_s -. elapsed_s) /. state.config.horizon_s in
  Float.max tau 0.001

(** Reservation price in dollars: s - q·γ·σ²·τ *)
let reservation_price (state : state) : float =
  let mid_f = Float.of_int state.mid_price_cents /. 100.0 in
  let tau = time_remaining state in
  let cfg = state.config in
  mid_f -. (Float.of_int state.inventory *. cfg.gamma *. cfg.sigma *. cfg.sigma *. tau)

(** Optimal half-spread in dollars, clamped to min_spread_cents / 200. *)
let optimal_half_spread (state : state) : float =
  let tau = time_remaining state in
  let cfg = state.config in
  let sigma2 = cfg.sigma *. cfg.sigma in
  let raw = (cfg.gamma *. sigma2 *. tau
             +. (2.0 /. cfg.gamma) *. Float.log (1.0 +. cfg.gamma /. cfg.k))
            /. 2.0
  in
  let floor = Float.of_int cfg.min_spread_cents /. 200.0 in
  Float.max raw floor

(** Fraction of evaluated fills that were adverse. *)
let adverse_ratio (state : state) : float =
  if state.total_evaluated = 0
  then 0.0
  else Float.of_int state.adverse_count /. Float.of_int state.total_evaluated

(** Spread multiplier: widen when adverse ratio exceeds 30%. *)
let spread_multiplier (state : state) : float =
  if Float.(adverse_ratio state > 0.30)
  then state.config.adverse_spread_mult
  else 1.0

(** Evaluate recent fills for adverse selection and prune old ones. *)
let evaluate_adverse (state : state) ~(now : Time_ns.t) : unit =
  let cfg = state.config in
  let delay_span = Time_ns.Span.of_sec cfg.adverse_eval_delay_s in
  let max_age_span = Time_ns.Span.of_sec (2.0 *. cfg.adverse_eval_delay_s) in
  let current_mid = state.mid_price_cents in
  (* Evaluate unevaluated fills that are old enough *)
  let fills =
    List.map state.recent_fills ~f:(fun fr ->
      if fr.evaluated
      then fr
      else
        let elapsed = Time_ns.diff now fr.timestamp in
        if Time_ns.Span.( >= ) elapsed delay_span
        then (
          let fill_mid_f = Float.of_int fr.mid_at_fill_cents in
          let movement_bps =
            if Float.(fill_mid_f <= 0.0)
            then 0.0
            else
              Float.of_int (current_mid - fr.mid_at_fill_cents)
              *. 10000.0 /. fill_mid_f
          in
          let is_adverse =
            match fr.side with
            | Buy -> Float.( < ) movement_bps (Float.neg cfg.adverse_threshold_bps)
            | Sell -> Float.( > ) movement_bps cfg.adverse_threshold_bps
          in
          state.total_evaluated <- state.total_evaluated + 1;
          if is_adverse then state.adverse_count <- state.adverse_count + 1;
          { fr with evaluated = true })
        else fr)
  in
  (* Prune fills older than 2x eval delay *)
  let fills =
    List.filter fills ~f:(fun fr ->
      let age = Time_ns.diff now fr.timestamp in
      Time_ns.Span.( < ) age max_age_span)
  in
  state.recent_fills <- fills

(** Generate two-sided quotes from current orderbook.

    Returns bid and/or ask signals based on inventory limits. *)
let on_tick (state : state) (ob : orderbook) : Strategy_intf.signal list =
  match mid_price_cents ob with
  | None -> []
  | Some mid ->
    state.mid_price_cents <- mid;
    (* Lazily initialize session start on first tick *)
    if Time_ns.equal state.session_start Time_ns.epoch
    then state.session_start <- Time_ns.now ();
    (* Evaluate adverse selection on recent fills *)
    evaluate_adverse state ~now:(Time_ns.now ());
    if state.paused then []
    else
      let r = reservation_price state in
      let half = optimal_half_spread state *. spread_multiplier state in
      (* Linear inventory skew: shift both quotes away from inventory *)
      let skew_cents =
        state.config.skew_factor
        *. Float.of_int state.inventory
        *. Float.of_int state.config.min_spread_cents
      in
      let bid_cents =
        Float.to_int (r *. 100.0 -. half *. 100.0 -. skew_cents)
      in
      let ask_cents =
        Float.to_int (r *. 100.0 +. half *. 100.0 -. skew_cents)
      in
      (* Crossed quotes — something is wrong, skip *)
      if bid_cents >= ask_cents then []
      else
        let inv = state.inventory in
        let max_pos = state.config.max_position in
        let reason =
          sprintf "market_maker: inv=%d mid=%d bid=%d ask=%d"
            inv mid bid_cents ask_cents
        in
        let bid_signal : Strategy_intf.signal =
          { instrument = state.config.instrument
          ; side = Buy
          ; price_cents = bid_cents
          ; quantity = 1
          ; reason
          }
        in
        let ask_signal : Strategy_intf.signal =
          { instrument = state.config.instrument
          ; side = Sell
          ; price_cents = ask_cents
          ; quantity = 1
          ; reason
          }
        in
        if inv >= max_pos then
          (* At max long — only sell *)
          [ ask_signal ]
        else if inv <= -max_pos then
          (* At max short — only buy *)
          [ bid_signal ]
        else
          [ bid_signal; ask_signal ]

(** Process a fill: update inventory and record for adverse selection. *)
let on_fill (state : state) (fill : fill) : unit =
  let signed_qty = fill.quantity * side_sign fill.side in
  let new_inv = state.inventory + signed_qty in
  let max_pos = state.config.max_position in
  state.inventory <- Int.max (-max_pos) (Int.min max_pos new_inv);
  let fr : fill_record =
    { timestamp = fill.timestamp
    ; side = fill.side
    ; mid_at_fill_cents = state.mid_price_cents
    ; evaluated = false
    }
  in
  state.recent_fills <- fr :: state.recent_fills

(** Set the paused flag — paused strategy emits no signals. *)
let set_paused (state : state) (p : bool) : unit =
  state.paused <- p

(** Serialize state to JSON for checkpointing. *)
let snapshot (state : state) : Yojson.Safe.t =
  `Assoc
    [ "inventory", `Int state.inventory
    ; "adverse_count", `Int state.adverse_count
    ; "total_evaluated", `Int state.total_evaluated
    ; "mid_price_cents", `Int state.mid_price_cents
    ; "paused", `Bool state.paused
    ]

(** Restore state from a JSON checkpoint. *)
let restore (state : state) (json : Yojson.Safe.t) : unit =
  match json with
  | `Assoc assoc ->
    let get_int key default =
      match List.Assoc.find assoc key ~equal:String.equal with
      | Some (`Int v) -> v
      | _ -> default
    in
    let get_bool key default =
      match List.Assoc.find assoc key ~equal:String.equal with
      | Some (`Bool v) -> v
      | _ -> default
    in
    state.inventory <- get_int "inventory" state.inventory;
    state.adverse_count <- get_int "adverse_count" state.adverse_count;
    state.total_evaluated <- get_int "total_evaluated" state.total_evaluated;
    state.mid_price_cents <- get_int "mid_price_cents" state.mid_price_cents;
    state.paused <- get_bool "paused" state.paused
  | _ -> ()

(** Strategy name for logging. *)
let name = "market_maker"

(** Create a strategy record with encapsulated state.

    The returned closures capture a mutable ref to market maker state.
    The strategy filters orderbooks for its configured instrument and
    generates two-sided quotes on each tick. *)
let create_strategy ~(config : config) ?pin_model () : Strategy_intf.strategy =
  let state = ref (create config) in
  { Strategy_intf.name
  ; on_tick = (fun orderbooks regime ->
      let ob_opt =
        List.find orderbooks ~f:(fun ob ->
          [%compare.equal: instrument] ob.instrument config.instrument)
      in
      match ob_opt with
      | None -> []
      | Some ob ->
        (* Update pause state from PIN model if wired *)
        (match pin_model with
         | Some pm ->
           let should_pause = Sibyl_risk.Pin_model.should_pause pm in
           set_paused !state should_pause
         | None -> ());
        (* Apply regime adaptation to spread + position cap *)
        let adapted_config = match regime with
          | None -> config
          | Some rs ->
            let a = Regime_adapter.adapt rs in
            { config with
              min_spread_cents = Int.max 1
                (Float.to_int (Float.round_nearest
                  (Float.of_int config.min_spread_cents *. a.spread_mult)))
            ; max_position = Int.max 1
                (Float.to_int (Float.round_nearest
                  (Float.of_int config.max_position *. a.position_cap_mult)))
            ; gamma = config.gamma *. a.spread_mult
            }
        in
        let prev_config = (!state).config in
        state := { !state with config = adapted_config };
        let signals = on_tick !state ob in
        state := { !state with config = prev_config };
        signals)
  ; on_fill = (fun fill ->
      on_fill !state fill;
      (* Feed fill to PIN model for trade classification *)
      match pin_model with
      | Some pm ->
        Sibyl_risk.Pin_model.update pm ~fill ~mid_cents:(!state).mid_price_cents
      | None -> ())
  ; portfolio_greeks = (fun () ->
      Sibyl_contract.Greeks.zero)
  ; get_vol_arb_status = None
  }

(* -- Lambda calibration (Item 5.1) ---------------------------------------- *)

type calibration_bucket =
  { distance_cents : float
  ; fill_count : int
  ; duration_hours : float
  }

let calibrate_intensity (buckets : calibration_bucket list) : (float * float) option =
  let valid = List.filter buckets ~f:(fun b ->
    b.fill_count >= 2 && Float.(b.duration_hours > 0.01)) in
  if List.length valid < 3 then None
  else
    let points = List.map valid ~f:(fun b ->
      let rate = Float.of_int b.fill_count /. b.duration_hours in
      (b.distance_cents, Float.log rate)) in
    let n = Float.of_int (List.length points) in
    let x_sum = List.sum (module Float) points ~f:fst in
    let y_sum = List.sum (module Float) points ~f:snd in
    let x_mean = x_sum /. n in
    let y_mean = y_sum /. n in
    let xy = List.sum (module Float) points ~f:(fun (x, y) ->
      (x -. x_mean) *. (y -. y_mean)) in
    let xx = List.sum (module Float) points ~f:(fun (x, _) ->
      (x -. x_mean) *. (x -. x_mean)) in
    if Float.(xx < 1e-12) then None
    else
      let slope = xy /. xx in
      let intercept = y_mean -. slope *. x_mean in
      let k = Float.neg slope in
      let big_a = Float.exp intercept in
      if Float.(k <= 0.0) then None
      else Some (big_a, k)
