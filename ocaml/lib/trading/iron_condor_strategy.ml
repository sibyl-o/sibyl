(** Iron condor strategy — range-bound income on high IV rank stocks.

    Sells OTM put spread + OTM call spread on the same expiry.
    Profits when underlying stays within the short strikes.

    SOTA parameters (Options Trading IQ, tastytrade research):
    - Short strike delta: 15-20 (70% base win rate)
    - DTE: 45 days
    - IV Rank min: 50
    - Width: $5 strikes
    - Management: 50% profit take, 21 DTE exit, roll untested side
    - Max 2-3% portfolio per IC *)

open! Core
open Sibyl_contract.Instrument
module Greeks = Sibyl_contract.Greeks

type config =
  { iv_rank_min : float          (** Min IV rank, default 50.0 *)
  ; short_delta : float          (** Short strike delta, default 0.16 *)
  ; long_delta : float           (** Long wing delta, default 0.05 *)
  ; wing_width_dollars : float   (** Width of each spread, default 5.0 *)
  ; target_dte_days : int        (** Target DTE, default 45 *)
  ; profit_target_pct : float    (** Take profit, default 0.50 *)
  ; exit_dte : int               (** Close at this DTE regardless, default 21 *)
  ; max_positions : int          (** Max concurrent ICs, default 3 *)
  ; max_loss_pct : float         (** Max loss per IC as % of portfolio, default 0.03 *)
  ; min_credit_cents : int       (** Min net credit, default 100 *)
  }

let default_config =
  { iv_rank_min = 50.0
  ; short_delta = 0.16
  ; long_delta = 0.05
  ; wing_width_dollars = 5.0
  ; target_dte_days = 45
  ; profit_target_pct = 0.50
  ; exit_dte = 21
  ; max_positions = 3
  ; max_loss_pct = 0.03
  ; min_credit_cents = 100
  }

type ic_position =
  { underlying : string
  ; short_put_strike : float
  ; short_call_strike : float
  ; long_put_strike : float
  ; long_call_strike : float
  ; net_credit_cents : int
  ; contracts : int
  ; opened_at : string
  ; spot_at_open : float    (** Spot at fill — fallback greeks input if live data is stale *)
  ; sigma_at_open : float   (** IV at fill — fallback greeks input if live data is stale *)
  }

(** Compute iron condor strikes from spot and vol.
    Short strikes at ~short_delta distance, long wings at wing_width further out. *)
let compute_ic_strikes ~spot ~sigma ~tau ~(config : config) =
  let short_distance = config.short_delta *. sigma *. Float.sqrt tau *. 2.0 in
  let short_put = spot *. (1.0 -. short_distance) in
  let short_call = spot *. (1.0 +. short_distance) in
  let long_put = short_put -. config.wing_width_dollars in
  let long_call = short_call +. config.wing_width_dollars in
  (short_put, short_call, long_put, long_call)

(** Remaining tenor (years) for a position opened at [opened_at], decaying the
    target DTE by elapsed wall-clock and flooring at one day so BS [tte] stays
    strictly positive (BS rejects tte <= 0). Unparseable timestamps assume no
    decay (full target DTE) rather than crashing. *)
let tau_remaining ~target_dte_days ~opened_at =
  let elapsed_days =
    match Stale_position_sweeper.parse_iso_time opened_at with
    | Some t0 -> Time_float.Span.to_day (Time_float.diff (Time_float.now ()) t0)
    | None -> 0.0
  in
  let remaining = Float.max (Float.of_int target_dte_days -. elapsed_days) 1.0 in
  remaining /. 365.0

(** True net Greeks for one iron condor: the per-share Black-Scholes Greeks of
    each leg, signed by position (short put/call = −1, long wings = +1) and
    scaled by contracts × 100 shares/contract, summed.

    This replaces the previous count×constant placeholder so the live-wired
    Greeks/CVaR risk ladder gates on REAL net exposure — in particular gamma and
    vega spike as spot drifts toward a short strike, which is exactly the danger
    the gate exists to catch. A leg with a non-positive strike (an un-backfilled
    position) or a BS error contributes zero rather than poisoning the sum. *)
let ic_net_greeks ~spot ~sigma ~tau (ic : ic_position) : Greeks.t =
  let qty = Float.of_int (ic.contracts * 100) in
  let leg sign opt_type strike =
    if Float.(strike <= 0.0) then Greeks.zero
    else
      match
        Sibyl_pricing.Black_scholes.greeks
          Sibyl_pricing.Black_scholes.
            { spot; strike; tte = tau; vol = sigma; rate = 0.05; option_type = opt_type }
      with
      | Ok g -> Greeks.scale g (sign *. qty)
      | Error _ -> Greeks.zero
  in
  Greeks.sum
    [ leg (-1.0) Put ic.short_put_strike
    ; leg 1.0 Put ic.long_put_strike
    ; leg (-1.0) Call ic.short_call_strike
    ; leg 1.0 Call ic.long_call_strike
    ]

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active : (string, ic_position) Hashtbl.t =
    Hashtbl.create (module String) ~size:8
  in
  (* Captures the target net_credit at signal-generation time so on_fill
     records the true credit, not just the first leg's premium. *)
  let pending_credit : (string, int) Hashtbl.t =
    Hashtbl.create (module String) ~size:8
  in
  (* IC: 4 legs per trade; roundtrip = 8 fills. Counter removes ticker after
     close completes so re-entry is possible. *)
  let legs_per_trade = 4 in
  let fills_counter : (string, int) Hashtbl.t =
    Hashtbl.create (module String) ~size:8
  in
  (* Strikes + (spot, IV) captured at signal time so on_fill can record the real
     leg geometry (on_fill only sees one leg's instrument, not the whole IC). *)
  let pending_strikes : (string, float * float * float * float) Hashtbl.t =
    Hashtbl.create (module String) ~size:8
  in
  let pending_open : (string, float * float) Hashtbl.t =
    Hashtbl.create (module String) ~size:8
  in
  (* Latest live (spot, IV) per ticker, refreshed every tick (even when the book
     is full) so portfolio_greeks reflects spot drift, not just the open snapshot. *)
  let latest_market : (string, float * float) Hashtbl.t =
    Hashtbl.create (module String) ~size:32
  in

  let on_tick _orderbooks regime =
    (* Purge stale IC positions held past 60 days (DTE + buffer) *)
    let stale = Stale_position_sweeper.purge_by_field
      ~active
      ~get_opened_at:(fun ic -> ic.opened_at)
      ~max_age_days:Stale_position_sweeper.default_max_age_days
      () in
    List.iter stale ~f:(fun k ->
      Hashtbl.remove fills_counter k;
      Hashtbl.remove pending_credit k;
      Hashtbl.remove pending_strikes k;
      Hashtbl.remove pending_open k);
    (* VIX proxy: annualized decimal × 100 = VIX-equivalent percent *)
    let _vix = match regime with
      | Some rs -> rs.Regime.realized_vol *. 100.0 | None -> 20.0 in
    (* Read options market data once: refresh the live (spot, IV) greeks inputs
       for ALL active positions (even when the book is full) AND scan for new
       entries below. *)
    let market_data : (string, Sibyl_ipc.Message.options_market_data) Hashtbl.t =
      let tbl = Hashtbl.create (module String) ~size:32 in
      (match Sibyl_ipc.Bridge.read_options_market_data bridge with
       | Ok (Some queue) ->
         List.iter queue.tickers ~f:(fun omd ->
           Hashtbl.set tbl ~key:omd.ticker ~data:omd)
       | _ -> ());
      tbl
    in
    Hashtbl.iteri market_data ~f:(fun ~key:ticker ~data:omd ->
      let spot = Float.of_int omd.spot_price_cents /. 100.0 in
      if Float.(spot > 0.0) && Float.(omd.iv_30d > 0.0)
      then Hashtbl.set latest_market ~key:ticker ~data:(spot, omd.iv_30d));
    let n_active = Hashtbl.length active in
    if n_active >= config.max_positions then []
    else begin
      (* Read live options chain for real contract selection *)
      let chain_data : (string, Sibyl_ipc.Message.options_chain_contract list) Hashtbl.t =
        let tbl = Hashtbl.create (module String) ~size:32 in
        (match Sibyl_ipc.Bridge.read_options_chain bridge with
         | Ok (Some queue) ->
           List.iter queue.tickers ~f:(fun td ->
             Hashtbl.set tbl ~key:td.underlying ~data:td.contracts)
         | _ -> ());
        tbl
      in

      (* Scan all tickers with market data — no ML signals needed *)
      Hashtbl.fold market_data ~init:[] ~f:(fun ~key:ticker ~data:omd acc ->
        if Hashtbl.mem active ticker then acc
        else
          match Hashtbl.find chain_data ticker with
          | None -> acc  (* no chain data *)
          | Some _contracts ->
          let omd = omd in
          let spot = Float.of_int omd.spot_price_cents /. 100.0 in
          let sigma = omd.iv_30d in
          let iv_rank = omd.iv_rank in
          let gex_sign = omd.gex_sign in
          let conviction = omd.conviction in
          let pc_ratio = omd.pc_ratio in
          (* Gate: IV rank > 50, neutral conviction, positive GEX, P/C not extreme *)
          if Float.(iv_rank < config.iv_rank_min) then acc
          else if Float.(Float.abs (conviction -. 0.5) > 0.15) then acc
          else if gex_sign = -1 then acc  (* don't sell IC in trending regime *)
          else if Float.(pc_ratio > 2.0) then acc  (* extreme put buying = crash risk *)
          else if Float.(spot <= 0.0) then acc
          else begin
          let tau = Float.of_int config.target_dte_days /. 365.0 in
          let (sp, sc, lp, lc) = compute_ic_strikes ~spot ~sigma ~tau ~config in

          (* Price all 4 legs *)
          let price_opt opt_type strike =
            match Sibyl_pricing.Black_scholes.price
              Sibyl_pricing.Black_scholes.{ spot; strike; tte = tau;
                vol = sigma; rate = 0.05; option_type = opt_type } with
            | Ok px -> px *. 100.0 | Error _ -> 0.0
          in
          let short_put_prem = price_opt Put sp in
          let long_put_prem = price_opt Put lp in
          let short_call_prem = price_opt Call sc in
          let long_call_prem = price_opt Call lc in

          let net_credit = (short_put_prem +. short_call_prem)
            -. (long_put_prem +. long_call_prem) in
          let net_credit_cents = Float.to_int net_credit in

          if net_credit_cents < config.min_credit_cents then acc
          else begin
            (* Record target credit + leg geometry + open snapshot for on_fill. *)
            Hashtbl.set pending_credit ~key:ticker ~data:net_credit_cents;
            Hashtbl.set pending_strikes ~key:ticker ~data:(sp, sc, lp, lc);
            Hashtbl.set pending_open ~key:ticker ~data:(spot, sigma);
            let (_expiry_str, expiry_date) = Covered_call_strategy.target_expiry_date
              ~dte_days:config.target_dte_days in
            (* Emit all 4 legs as separate signals tagged with IC group.
               Each leg carries its own premium (not the net credit). *)
            let mk_leg opt_type strike_f side prem_cents reason_prefix =
              Strategy_intf.{
                instrument = Option {
                  underlying = ticker;
                  strike_cents = int_of_float (strike_f *. 100.0); expiry = expiry_date;
                  option_type = opt_type; style = American; multiplier = 100;
                  exchange = Alpaca;
                };
                side;
                price_cents = prem_cents;
                quantity = 1;
                reason = sprintf "IC-%s: %s @%.0f prem=%dc (net credit=%dc)"
                  reason_prefix ticker strike_f prem_cents net_credit_cents;
              }
            in
            mk_leg Put sp Sell (Float.to_int short_put_prem) "SP"
            :: mk_leg Put lp Buy (Float.to_int long_put_prem) "LP"
            :: mk_leg Call sc Sell (Float.to_int short_call_prem) "SC"
            :: mk_leg Call lc Buy (Float.to_int long_call_prem) "LC"
            :: acc
          end
          end
      )
      (* Take complete 4-leg groups only — never truncate mid-condor *)
      |> fun sigs -> List.take sigs ((config.max_positions - n_active) * 4)
    end
  in

  let on_fill (fill : fill) =
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying | _ -> "" in
    if String.length ticker > 0 then begin
      let count = Hashtbl.find fills_counter ticker |> Option.value ~default:0 in
      let new_count = count + 1 in
      if new_count >= 2 * legs_per_trade then begin
        (* Full roundtrip complete — clear tracking *)
        Hashtbl.remove active ticker;
        Hashtbl.remove fills_counter ticker;
        Hashtbl.remove pending_credit ticker;
        Hashtbl.remove pending_strikes ticker;
        Hashtbl.remove pending_open ticker
      end else begin
        Hashtbl.set fills_counter ~key:ticker ~data:new_count;
        (* Only record on first opening fill per ticker — IC has 4 legs *)
        if not (Hashtbl.mem active ticker) then begin
          let net_credit_cents =
            match Hashtbl.find pending_credit ticker with
            | Some c -> c * fill.quantity * 100
            | None -> fill.price_cents * fill.quantity * 100
          in
          (* Real leg geometry + open snapshot captured at signal time; default
             to 0.0 (a leg the net-greeks sum skips) only if the pending entry
             was lost. *)
          let (sp, sc, lp, lc) =
            Hashtbl.find pending_strikes ticker |> Option.value ~default:(0.0, 0.0, 0.0, 0.0)
          in
          let (spot0, sigma0) =
            Hashtbl.find pending_open ticker |> Option.value ~default:(0.0, 0.0)
          in
          Hashtbl.set active ~key:ticker ~data:{
            underlying = ticker;
            short_put_strike = sp; short_call_strike = sc;
            long_put_strike = lp; long_call_strike = lc;
            net_credit_cents;
            contracts = fill.quantity;
            opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
            spot_at_open = spot0; sigma_at_open = sigma0;
          };
          Hashtbl.remove pending_credit ticker;
          Hashtbl.remove pending_strikes ticker;
          Hashtbl.remove pending_open ticker
        end
      end
    end
  in

  let portfolio_greeks () =
    Hashtbl.fold active ~init:Greeks.zero ~f:(fun ~key:ticker ~data:ic acc ->
      (* Prefer the live (spot, IV) refreshed each tick; fall back to the open
         snapshot so a held IC is never invisible to the gate. *)
      let (spot, sigma) =
        match Hashtbl.find latest_market ticker with
        | Some (s, v) when Float.(s > 0.0) && Float.(v > 0.0) -> (s, v)
        | _ -> (ic.spot_at_open, ic.sigma_at_open)
      in
      if Float.(spot <= 0.0) || Float.(sigma <= 0.0) then acc
      else
        let tau =
          tau_remaining ~target_dte_days:config.target_dte_days ~opened_at:ic.opened_at
        in
        Greeks.add acc (ic_net_greeks ~spot ~sigma ~tau ic))
  in

  { Strategy_intf.name = "iron_condor"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
