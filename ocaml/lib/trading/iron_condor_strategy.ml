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
open Sibyl_contract.Greeks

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

  let on_tick _orderbooks regime =
    (* Purge stale IC positions held past 60 days (DTE + buffer) *)
    let stale = Stale_position_sweeper.purge_by_field
      ~active
      ~get_opened_at:(fun ic -> ic.opened_at)
      ~max_age_days:Stale_position_sweeper.default_max_age_days
      () in
    List.iter stale ~f:(fun k ->
      Hashtbl.remove fills_counter k;
      Hashtbl.remove pending_credit k);
    (* VIX proxy: annualized decimal × 100 = VIX-equivalent percent *)
    let _vix = match regime with
      | Some rs -> rs.Regime.realized_vol *. 100.0 | None -> 20.0 in
    let n_active = Hashtbl.length active in
    if n_active >= config.max_positions then []
    else begin
      (* Read options market data for IV rank filtering *)
      let market_data : (string, Sibyl_ipc.Message.options_market_data) Hashtbl.t =
        let tbl = Hashtbl.create (module String) ~size:32 in
        (match Sibyl_ipc.Bridge.read_options_market_data bridge with
         | Ok (Some queue) ->
           List.iter queue.tickers ~f:(fun omd ->
             Hashtbl.set tbl ~key:omd.ticker ~data:omd)
         | _ -> ());
        tbl
      in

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
            (* Record target credit for on_fill to copy into tracking *)
            Hashtbl.set pending_credit ~key:ticker ~data:net_credit_cents;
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
        Hashtbl.remove pending_credit ticker
      end else begin
        Hashtbl.set fills_counter ~key:ticker ~data:new_count;
        (* Only record on first opening fill per ticker — IC has 4 legs *)
        if not (Hashtbl.mem active ticker) then begin
          let net_credit_cents =
            match Hashtbl.find pending_credit ticker with
            | Some c -> c * fill.quantity * 100
            | None -> fill.price_cents * fill.quantity * 100
          in
          Hashtbl.set active ~key:ticker ~data:{
            underlying = ticker;
            short_put_strike = 0.0; short_call_strike = 0.0;
            long_put_strike = 0.0; long_call_strike = 0.0;
            net_credit_cents;
            contracts = fill.quantity;
            opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
          };
          Hashtbl.remove pending_credit ticker
        end
      end
    end
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active) in
    (* IC is approximately delta-neutral, short gamma, positive theta, short vega *)
    { delta = 0.0; gamma = -0.02 *. n *. 100.0;
      theta = n *. 4.0; vega = -0.20 *. n *. 100.0; rho = 0.0 }
  in

  { Strategy_intf.name = "iron_condor"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
