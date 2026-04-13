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

  let on_tick _orderbooks regime =
    let _vix = match regime with
      | Some rs -> rs.Regime.realized_vol *. 400.0 | None -> 20.0 in
    let n_active = Hashtbl.length active in
    if n_active >= config.max_positions then []
    else begin
      let signals =
        match Sibyl_ipc.Bridge.read_signals bridge with
        | Ok (Some sq) -> sq.signals | _ -> []
      in

      (* IC targets neutral conviction — emit 4-leg signals per IC *)
      List.concat_map signals ~f:(fun (sig_ : Sibyl_ipc.Message.ml_signal) ->
        if Hashtbl.mem active sig_.instrument then []
        else
          (* Read real market data from IPC *)
          let omd_opt =
            match Sibyl_ipc.Bridge.read_options_market_data bridge with
            | Ok (Some queue) ->
              List.find queue.tickers ~f:(fun omd ->
                String.(omd.ticker = sig_.instrument))
            | _ -> None
          in
          match omd_opt with
          | None -> []  (* no real market data = skip, never fabricate vol *)
          | Some omd ->
          let spot = Float.of_int omd.spot_price_cents /. 100.0 in
          let sigma = omd.iv_30d in
          let iv_rank = omd.iv_rank in
          let gex_sign = omd.gex_sign in
          let conviction = omd.conviction in
          let pc_ratio = omd.pc_ratio in
          (* Gate: IV rank > 50, neutral conviction, positive GEX, P/C not extreme *)
          if Float.(iv_rank < Float.of_int (config.iv_rank_min |> Float.to_int)) then []
          else if Float.(Float.abs (conviction -. 0.5) > 0.15) then []
          else if gex_sign = -1 then []  (* don't sell IC in trending regime *)
          else if Float.(pc_ratio > 2.0) then []  (* extreme put buying = crash risk *)
          else if Float.(spot <= 0.0) then []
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

          if net_credit_cents < config.min_credit_cents then []
          else begin
            let (_expiry_str, expiry_date) = Covered_call_strategy.target_expiry_date
              ~dte_days:config.target_dte_days in
            (* Emit all 4 legs as separate signals tagged with IC group *)
            let mk_leg opt_type strike_f side reason_prefix =
              Strategy_intf.{
                instrument = Option {
                  underlying = sig_.instrument;
                  strike_cents = int_of_float (strike_f *. 100.0); expiry = expiry_date;
                  option_type = opt_type; style = American; multiplier = 100;
                  exchange = Alpaca;
                };
                side;
                price_cents = net_credit_cents;  (* net credit for the structure *)
                quantity = 1;
                reason = sprintf "IC-%s: %s @%.0f (credit=%dc)"
                  reason_prefix sig_.instrument strike_f net_credit_cents;
              }
            in
            [
              mk_leg Put sp Sell "SP";    (* short put *)
              mk_leg Put lp Buy "LP";     (* long put — wing protection *)
              mk_leg Call sc Sell "SC";    (* short call *)
              mk_leg Call lc Buy "LC";    (* long call — wing protection *)
            ]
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
    if String.length ticker > 0 then
      Hashtbl.set active ~key:ticker ~data:{
        underlying = ticker;
        short_put_strike = 0.0; short_call_strike = 0.0;
        long_put_strike = 0.0; long_call_strike = 0.0;
        net_credit_cents = fill.price_cents * fill.quantity;
        contracts = fill.quantity;
        opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
      }
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active) in
    (* IC is approximately delta-neutral, short gamma, positive theta, short vega *)
    { delta = 0.0; gamma = -0.02 *. n *. 100.0;
      theta = n *. 4.0; vega = -0.20 *. n *. 100.0; rho = 0.0 }
  in

  { Strategy_intf.name = "iron_condor"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
