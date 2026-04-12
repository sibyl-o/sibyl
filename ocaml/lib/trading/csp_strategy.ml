(** Cash-secured put (CSP) strategy — systematic put selling for value entry.

    Sells OTM puts on high-conviction stocks not currently held, acting as
    a paid limit buy order.  Part of the "wheel" cycle:
    CSP → assignment → covered call → call away → repeat.

    SOTA parameters (PUT Index research, WisdomTree 2025):
    - Delta: 0.20-0.30 (10-15% OTM)
    - DTE: 30-45 days
    - IV Rank min: 50 (sell rich premium)
    - Max 5% portfolio per position (cash-secured) *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_contract.Greeks

type config =
  { iv_rank_min : float          (** Min IV rank, default 50.0 *)
  ; conviction_min : float       (** Min model conviction to sell CSP, default 0.60 *)
  ; delta_target : float         (** Target put delta (absolute), default 0.25 *)
  ; target_dte_days : int        (** Target DTE, default 45 *)
  ; max_dte_days : int           (** Max DTE, default 60 *)
  ; min_dte_days : int           (** Min DTE, default 21 *)
  ; profit_target_pct : float    (** Take profit at this %, default 0.50 *)
  ; max_positions : int          (** Max concurrent CSPs, default 5 *)
  ; max_portfolio_pct : float    (** Max % of portfolio per CSP, default 0.05 *)
  ; min_premium_cents : int      (** Min premium per contract, default 75 *)
  }

let default_config =
  { iv_rank_min = 50.0
  ; conviction_min = 0.60
  ; delta_target = 0.25
  ; target_dte_days = 45
  ; max_dte_days = 60
  ; min_dte_days = 21
  ; profit_target_pct = 0.50
  ; max_positions = 5
  ; max_portfolio_pct = 0.05
  ; min_premium_cents = 75
  }

type csp_position =
  { underlying : string
  ; strike : float
  ; premium_received_cents : int
  ; contracts : int
  ; opened_at : string
  }

(** Compute put strike from spot and target delta.
    Approximate: strike ≈ spot × (1 - delta × σ × √τ × factor) *)
let compute_put_strike ~spot ~sigma ~tau ~delta_target =
  let otm_distance = delta_target *. sigma *. Float.sqrt tau *. 2.0 in
  spot *. (1.0 -. otm_distance)

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active_csps : (string, csp_position) Hashtbl.t =
    Hashtbl.create (module String) ~size:16
  in

  let on_tick _orderbooks _regime =
    let signals =
      match Sibyl_ipc.Bridge.read_signals bridge with
      | Ok (Some sq) -> sq.signals
      | _ -> []
    in

    (* Read real UW/FMP options market data *)
    let market_data : (string, Sibyl_ipc.Message.options_market_data) Hashtbl.t =
      let tbl = Hashtbl.create (module String) ~size:32 in
      (match Sibyl_ipc.Bridge.read_options_market_data bridge with
       | Ok (Some queue) ->
         List.iter queue.tickers ~f:(fun omd ->
           Hashtbl.set tbl ~key:omd.ticker ~data:omd)
       | _ -> ());
      tbl
    in

    let n_active = Hashtbl.length active_csps in
    if n_active >= config.max_positions then []
    else begin
      List.filter_map signals ~f:(fun (sig_ : Sibyl_ipc.Message.ml_signal) ->
        if Hashtbl.mem active_csps sig_.instrument then None
        else begin
          let omd = match Hashtbl.find market_data sig_.instrument with
            | Some d -> d
            | None -> { Sibyl_ipc.Message.ticker = sig_.instrument;
                spot_price_cents = 0; iv_30d = 0.30; rv_30d = 0.22;
                iv_rank = 0.0; iv_rv_spread = 0.0; gex_sign = 0;
                gex_zscore = 0.0; max_pain_cents = 0; si_float_pct = 0.0;
                squeeze_score = 0.0; pc_ratio = 1.0; inst_net_buying = 0.0;
                insider_conviction = 0.0; analyst_consensus = 0.0;
                seasonal_return = 0.0; dcf_upside = 0.0;
                conviction = sig_.confidence; shares_held = 0;
                updated_at = "" }
          in
          (* Gate: conviction, GEX, IV rank *)
          if Float.(omd.conviction < config.conviction_min) then None
          else if omd.gex_sign = -1 then None  (* don't sell puts in trending regime *)
          else if Float.(omd.iv_rank < Float.of_int (config.iv_rank_min |> Float.to_int)) then None
          else begin
            let spot = Float.of_int omd.spot_price_cents /. 100.0 in
            if Float.(spot <= 0.0) then None
            else begin
            let sigma = omd.iv_30d in
          let tau = Float.of_int config.target_dte_days /. 365.0 in
          let strike = compute_put_strike ~spot ~sigma ~tau
            ~delta_target:config.delta_target in

          let bs_params = Sibyl_pricing.Black_scholes.{
            spot; strike; tte = tau; vol = sigma; rate = 0.05;
            option_type = Put
          } in
          let premium_cents = match Sibyl_pricing.Black_scholes.price bs_params with
            | Ok px -> Float.to_int (px *. 100.0)
            | Error _ -> 0
          in

          if premium_cents < config.min_premium_cents then None
          else begin
            let (_expiry_str, expiry_date) = Covered_call_strategy.target_expiry_date
              ~dte_days:config.target_dte_days in
            Some Strategy_intf.{
              instrument = Option {
                underlying = sig_.instrument;
                strike_cents = int_of_float (strike *. 100.0); expiry = expiry_date;
                option_type = Put; style = American; multiplier = 100;
                exchange = Alpaca;
              };
              side = Sell;
              price_cents = premium_cents;
              quantity = 1;
              reason = sprintf "CSP: %s 1@%.0f conv=%.2f prem=%dc"
                sig_.instrument strike sig_.confidence premium_cents;
            }
          end
        end end end
      )
      |> fun sigs -> List.take sigs (config.max_positions - n_active)
    end
  in

  let on_fill (fill : fill) =
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying | _ -> "" in
    if String.length ticker > 0 then
      Hashtbl.set active_csps ~key:ticker ~data:{
        underlying = ticker;
        strike = (match fill.instrument with Option { strike_cents; _ } -> Float.of_int strike_cents /. 100.0 | _ -> 0.0);
        premium_received_cents = fill.price_cents * fill.quantity * 100;
        contracts = fill.quantity;
        opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
      }
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active_csps) in
    { delta = -0.25 *. n *. 100.0; gamma = 0.0; theta = n *. 2.0;
      vega = 0.0; rho = 0.0 }
  in

  { Strategy_intf.name = "csp_wheel"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
