(** Covered call strategy — systematic call selling on equity positions.

    For each equity position with low conviction (from Python ML model),
    sells an OTM call using Israelov & Nielsen (2015) optimal strike
    selection.  Only trades when IV rank > threshold (selling expensive vol).

    Reads:
      signals.json     — Python ML conviction scores per ticker
      regime.json      — HMM regime + vol data
    Writes:
      order_request.json — order for Python proxy to execute on Public.com

    Strategy parameters from SOTA research:
      - Delta target: 0.10 (10-delta, far OTM — best in backtests)
      - DTE target: 30 days
      - IV rank min: 30 (only sell when vol is not cheap)
      - Profit target: 50% of premium collected
      - Roll trigger: DTE < 10 or profit > 50%
      - Block: earnings within DTE window *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_contract.Greeks

(** Covered call strategy configuration. *)
type config =
  { signal_max_age_s : float     (** Shared ML envelope/signal TTL, default300s *)
  ; iv_rank_min : float          (** Min IV rank to sell calls, default 30.0 *)
  ; conviction_max : float       (** Max conviction to overlay, default 0.50 *)
  ; otm_factor : float           (** Israelov sigma multiplier, default 0.50 *)
  ; target_dte_days : int        (** Target days to expiry, default 30 *)
  ; max_dte_days : int           (** Max acceptable DTE, default 45 *)
  ; min_dte_days : int           (** Min DTE (avoid near-expiry), default 14 *)
  ; profit_target_pct : float    (** Close at this % of max profit, default 0.50 *)
  ; roll_dte_threshold : int     (** Roll when DTE falls below this, default 10 *)
  ; max_positions : int          (** Max concurrent covered calls, default 10 *)
  ; min_premium_cents : int      (** Min premium per contract to bother, default 50 *)
  }

let default_config =
  { signal_max_age_s = Sibyl_ipc.Signal_admission.default_max_age_s
  ; iv_rank_min = 30.0
  ; conviction_max = 0.50
  ; otm_factor = 0.50
  ; target_dte_days = 30
  ; max_dte_days = 45
  ; min_dte_days = 14
  ; profit_target_pct = 0.50
  ; roll_dte_threshold = 10
  ; max_positions = 10
  ; min_premium_cents = 50
  }

(** Per-position state for an active covered call. *)
type cc_position =
  { underlying : string
  ; option_symbol : string       (** OCC symbol *)
  ; strike : float
  ; expiry_date : string         (** ISO date *)
  ; premium_received_cents : int
  ; contracts : int
  ; opened_at : string           (** ISO timestamp *)
  }

(** Candidate from IPC signals — equity position eligible for CC. *)
type candidate =
  { ticker : string
  ; shares_held : int            (** From equity position *)
  ; conviction : float           (** ML model conviction, 0.0-1.0 *)
  ; iv_rank : float              (** From UW vol data via regime/signals *)
  ; spot_price : float
  ; implied_vol : float
  }

(** Generate an OCC symbol for an equity call option.
    Format: AAPL260620C00200000 (ticker + YYMMDD + C/P + strike*1000 padded to 8) *)
let make_occ_symbol ~ticker ~expiry_date ~strike =
  let date_part =
    (* expiry_date is "2026-06-20", need "260620" *)
    let parts = String.split expiry_date ~on:'-' in
    match parts with
    | [y; m; d] ->
      let yy = String.suffix y 2 in
      sprintf "%s%s%s" yy m d
    | _ -> "000000"
  in
  let strike_int = Float.to_int (strike *. 1000.0) in
  sprintf "%s%sC%08d" (String.uppercase ticker) date_part strike_int

(** Compute target expiry date ~N days from now. Returns (date_string, Date.t). *)
let target_expiry_date ~dte_days =
  let open Time_float in
  let now = now () in
  let target = add now (Span.of_day (Float.of_int dte_days)) in
  let d = to_date target ~zone:Time_float.Zone.utc in
  (Date.to_string d, d)

(** Evaluate a candidate for covered call writing. *)
let evaluate_candidate ?(earnings_within_tenor = false) (config : config) (c : candidate)
    : Strategy_intf.signal option =
  (* Gate (ADR-018 P1): never write a call across an earnings date inside the
     option's tenor — assignment-into-a-gap risk. This is the documented
     "Block: earnings within DTE window" (see the module header) that was never
     actually implemented; it directly serves the covered_call
     assignment_rate<25% soak gate. Fail-open at the caller: only a CONFIRMED
     earnings date inside the tenor sets this true. *)
  if earnings_within_tenor then None
  (* Gate: IV rank must be above minimum *)
  else if Float.(c.iv_rank < config.iv_rank_min) then None
  (* Gate: only overlay on low conviction positions *)
  else if Float.(c.conviction > config.conviction_max) then None
  (* Gate: need at least 100 shares for 1 contract *)
  else if c.shares_held < 100 then None
  else begin
    (* Compute optimal strike via Israelov *)
    let tau = Float.of_int config.target_dte_days /. 365.0 in
    let cc_params = Covered_call.{
      spot = c.spot_price;
      sigma = c.implied_vol;
      rate = 0.05;  (* risk-free rate *)
      tau;
      otm_factor = config.otm_factor;
    } in
    let strike = Covered_call.optimal_strike cc_params in
    let premium = Covered_call.expected_premium cc_params in
    let premium_cents = Float.to_int (premium *. 100.0) in

    (* Gate: minimum premium *)
    if premium_cents < config.min_premium_cents then None
    else begin
      let contracts = c.shares_held / 100 in
      let (expiry_str, expiry_date) = target_expiry_date ~dte_days:config.target_dte_days in
      let occ_symbol = make_occ_symbol ~ticker:c.ticker ~expiry_date:expiry_str ~strike in
      let _ = occ_symbol in  (* used in order_request IPC, not in signal *)

      Some Strategy_intf.{
        instrument = Option {
          underlying = c.ticker;
          strike_cents = int_of_float (strike *. 100.0);
          expiry = expiry_date;
          option_type = Call;
          style = American;
          multiplier = 100;
          exchange = Alpaca;
        };
        side = Sell;
        price_cents = premium_cents;
        quantity = contracts;
        reason = sprintf "CC: %s %d@%.0f IV_rank=%.0f conv=%.2f prem=%dc"
          c.ticker contracts strike c.iv_rank c.conviction premium_cents;
      }
    end
  end

(** Create the covered call strategy instance.

    Reads IPC signals to identify eligible positions, generates sell-call
    signals that the Python order proxy will execute on Public.com. *)
let create_strategy ?(now = Time_ns.now) ~(config : config)
    ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  Sibyl_ipc.Signal_admission.validate_max_age_s config.signal_max_age_s;
  (* Track active covered call positions *)
  let active_ccs : (string, cc_position) Hashtbl.t =
    Hashtbl.create (module String) ~size:32
  in

  let on_tick _orderbooks _regime =
    let _stale = Stale_position_sweeper.purge_by_field
      ~active:active_ccs ~get_opened_at:(fun cc -> cc.opened_at)
      ~max_age_days:Stale_position_sweeper.default_max_age_days () in
    (* Read ML signals from Python for conviction scores *)
    let signals =
      match Sibyl_ipc.Bridge.read_signals bridge with
      | Ok (Some sq) ->
        Sibyl_ipc.Signal_admission.admit_queue ~now:(now ())
          ~max_age_s:config.signal_max_age_s sq
        |> List.map ~f:(fun accepted -> accepted.signal)
      | _ -> []
    in

    (* Read real UW/FMP options market data from IPC *)
    let market_data : (string, Sibyl_ipc.Message.options_market_data) Hashtbl.t =
      let tbl = Hashtbl.create (module String) ~size:32 in
      (match Sibyl_ipc.Bridge.read_options_market_data bridge with
       | Ok (Some queue) ->
         List.iter queue.tickers ~f:(fun omd ->
           Hashtbl.set tbl ~key:omd.ticker ~data:omd)
       | _ -> ());
      tbl
    in

    (* ADR-018 P1: earnings calendar for the across-earnings block. A name with
       a confirmed earnings date inside the call's tenor is suppressed below.
       Fail-open: a missing/empty calendar (Bridge returns None / no entry)
       blocks nothing — only a CONFIRMED future date suppresses, so a dead feed
       degrades to today's behavior rather than freezing the book. *)
    let today = Date.today ~zone:Time_float.Zone.utc in
    let earnings_days : (string, int) Hashtbl.t =
      let tbl = Hashtbl.create (module String) ~size:32 in
      (match Sibyl_ipc.Bridge.read_earnings_calendar bridge with
       | Ok (Some cal) ->
         List.iter cal.earnings ~f:(fun e ->
           try
             let days = Date.diff (Date.of_string e.date) today in
             if days >= 0 then Hashtbl.set tbl ~key:e.ticker ~data:days
           with _ -> ())
       | _ -> ());
      tbl
    in

    (* Check position count *)
    let n_active = Hashtbl.length active_ccs in
    if n_active >= config.max_positions then []
    else begin
      (* Build candidates from signals + real market data *)
      let candidates =
        List.filter_map signals ~f:(fun (sig_ : Sibyl_ipc.Message.ml_signal) ->
          match Hashtbl.find market_data sig_.instrument with
          | None -> None  (* no market data for this ticker — skip *)
          | Some omd ->
            let conviction = omd.conviction in
            let spot = Float.of_int omd.spot_price_cents /. 100.0 in
            if not (Sibyl_ipc.Signal_admission.valid_confidence conviction) then None
            else if Float.(spot <= 0.0) then None  (* invalid spot — skip *)
            else if Float.(conviction > config.conviction_max) then None
            (* Block if squeeze risk too high *)
            else if Float.(omd.squeeze_score > 2.0) then None
            (* Block if strong seasonal month (don't cap upside) *)
            else if Float.(omd.seasonal_return > 0.05) then None
            else
              Some { ticker = sig_.instrument
                   ; shares_held = omd.shares_held
                   ; conviction
                   ; iv_rank = omd.iv_rank
                   ; spot_price = spot
                   ; implied_vol = omd.iv_30d
                   }
        )
      in

      (* Evaluate each candidate *)
      let new_signals =
        List.filter_map candidates ~f:(fun c ->
          if Hashtbl.mem active_ccs c.ticker then None
          else
            let earnings_within_tenor =
              match Hashtbl.find earnings_days c.ticker with
              | Some d -> d <= config.target_dte_days
              | None -> false
            in
            evaluate_candidate ~earnings_within_tenor config c
        )
      in

      (* Cap at available slots *)
      let available = config.max_positions - n_active in
      List.take new_signals (Int.max 0 available)
    end
  in

  let on_fill (fill : fill) =
    (* Side-aware on_fill:
       - CC opens by SELLING a call. First sell fill on a ticker = new CC.
       - CC closes by BUYING back the call. Buy fill = remove tracking.
       Without side branching, close fills overwrite premium_received_cents
       with the close-price and never let the ticker re-enter. *)
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying
      | _ -> ""
    in
    if String.length ticker > 0 then
      match fill.side with
      | Sell ->
        (* Opening fill — only record if we don't already have one *)
        if not (Hashtbl.mem active_ccs ticker) then begin
          let cc = {
            underlying = ticker;
            option_symbol = instrument_to_string fill.instrument;
            strike = (match fill.instrument with
              | Option { strike_cents; _ } -> Float.of_int strike_cents /. 100.0
              | _ -> 0.0);
            expiry_date = (match fill.instrument with
              | Option { expiry; _ } -> Date.to_string expiry
              | _ -> "");
            premium_received_cents = fill.price_cents * fill.quantity * 100;  (* 100x options multiplier *)
            contracts = fill.quantity;
            opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
          } in
          Hashtbl.set active_ccs ~key:ticker ~data:cc
        end
      | Buy ->
        (* Closing fill — remove tracking so ticker is available for re-entry *)
        Hashtbl.remove active_ccs ticker
  in

  let portfolio_greeks () =
    (* Aggregate Greeks from active CC positions.
       Note: theta approximation divides total premium by 30 days — this is a
       rough linear estimate, not true BS theta. It directionally represents
       positive decay accrual (short call seller benefits from time). A more
       accurate formulation would use BS theta from black_scholes.ml with
       current spot/vol, but requires data beyond what active_ccs tracks.
       For now, the approximation is informational (not used for trading). *)
    let total = ref { delta = 0.0; gamma = 0.0; theta = 0.0; vega = 0.0; rho = 0.0 } in
    Hashtbl.iter active_ccs ~f:(fun cc ->
      (* Short call reduces delta, adds negative gamma *)
      let delta_per = -0.10 *. Float.of_int cc.contracts *. 100.0 in
      let approx_theta_per_day =
        Float.of_int cc.premium_received_cents /. 30.0 in
      total := { !total with
        delta = !total.delta +. delta_per;
        gamma = !total.gamma -. (0.005 *. Float.of_int cc.contracts *. 100.0);
        theta = !total.theta +. approx_theta_per_day;
        vega = !total.vega -. (0.50 *. Float.of_int cc.contracts);
      }
    );
    !total
  in

  { Strategy_intf.
    name = "covered_call"
  ; on_tick
  ; on_fill
  ; portfolio_greeks
  ; get_vol_arb_status = None
  }
