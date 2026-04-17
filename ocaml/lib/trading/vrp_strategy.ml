(** Volatility risk premium (VRP) harvest strategy.

    Systematically sells options when IV exceeds RV, capturing the
    persistent volatility risk premium.  Port of Python VRPHarvestStrategy
    with full OCaml BS pricing.

    SOTA parameters (Bollerslev 2009, Ilmanen 2011, Israelov & Nielsen 2015):
    - VRP threshold: IV - RV >= 4 vol points for puts, >= 6 for spreads
    - VIX tiers: full @ <20, 80% @ <30, 50% @ <40, 25% @ <50, 0% @ >50
    - Strategy: 25-delta strangle or put spread
    - Tail hedge: buy 5-10 delta puts (costs 15-20% of premium)
    - Max 2% portfolio per position *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_contract.Greeks

type config =
  { vrp_put_threshold : float    (** Min IV-RV for put selling, default 4.0 *)
  ; vrp_spread_threshold : float (** Min IV-RV for spread selling, default 6.0 *)
  ; vix_panic_level : float      (** Block all new positions, default 35.0 *)
  ; vix_hard_block : float       (** Close all positions, default 50.0 *)
  ; delta_target : float         (** Short strike delta, default 0.25 *)
  ; hedge_delta : float          (** Long hedge delta, default 0.05 *)
  ; target_dte_days : int        (** Target DTE, default 30 *)
  ; profit_target_pct : float    (** Take profit, default 0.50 *)
  ; stop_loss_multiplier : float (** Close at N× premium received, default 2.0 *)
  ; max_positions : int          (** Max concurrent VRP positions, default 5 *)
  ; max_portfolio_risk_pct : float (** Max portfolio at risk, default 0.02 *)
  ; base_kelly : float           (** Base Kelly fraction, default 0.10 *)
  ; max_kelly : float            (** Max Kelly fraction, default 0.25 *)
  }

let default_config =
  { vrp_put_threshold = 4.0
  ; vrp_spread_threshold = 6.0
  ; vix_panic_level = 35.0
  ; vix_hard_block = 50.0
  ; delta_target = 0.25
  ; hedge_delta = 0.05
  ; target_dte_days = 30
  ; profit_target_pct = 0.50
  ; stop_loss_multiplier = 2.0
  ; max_positions = 5
  ; max_portfolio_risk_pct = 0.02
  ; base_kelly = 0.10
  ; max_kelly = 0.25
  }

(** VIX-tiered sizing multiplier. *)
let vix_sizing_mult vix =
  if Float.(vix < 20.0) then 1.0
  else if Float.(vix < 30.0) then 0.80
  else if Float.(vix < 40.0) then 0.50
  else if Float.(vix < 50.0) then 0.25
  else 0.0

type vrp_position =
  { underlying : string
  ; structure : string  (* "put" or "spread" *)
  ; premium_received_cents : int
  ; contracts : int
  ; opened_at : string
  }

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active : (string, vrp_position) Hashtbl.t =
    Hashtbl.create (module String) ~size:16
  in

  let on_tick _orderbooks regime =
    let _stale = Stale_position_sweeper.purge_by_field
      ~active ~get_opened_at:(fun p -> p.opened_at)
      ~max_age_days:Stale_position_sweeper.default_max_age_days () in
    (* Extract vol regime data *)
    (* VIX proxy: regime.realized_vol is annualized decimal (e.g. 0.20 = 20%).
       VIX is annualized vol × 100 (already in % units).
       Previous code was realized_vol × 400 = 4x too large, always tripping
       the panic gate.  Correct conversion: × 100. *)
    let vix_level = match regime with
      | Some rs -> rs.Regime.realized_vol *. 100.0
      | None -> 20.0
    in

    (* VIX panic gate *)
    if Float.(vix_level >= config.vix_panic_level) then []
    else begin
      let n_active = Hashtbl.length active in
      if n_active >= config.max_positions then []
      else begin
        (* Scan all tickers from market data — no ML signals needed *)
        let all_market_data =
          match Sibyl_ipc.Bridge.read_options_market_data bridge with
          | Ok (Some queue) -> queue.tickers | _ -> []
        in

        let sizing = vix_sizing_mult vix_level in
        if Float.(sizing <= 0.0) then []
        else begin
          List.filter_map all_market_data ~f:(fun (omd : Sibyl_ipc.Message.options_market_data) ->
            if Hashtbl.mem active omd.ticker then None
            else begin
              let market_data = Some omd
              in
              let spot, iv, rv = match market_data with
                | Some omd ->
                  let s = Float.of_int omd.spot_price_cents /. 100.0 in
                  (s, omd.iv_30d, omd.rv_30d)
                | None -> (100.0, 0.30, 0.22)  (* fallback *)
              in
              (* Gate: only sell vol in suppression regime *)
              let gex_ok = match market_data with
                | Some omd -> omd.gex_sign >= 0  (* +1 or 0 *)
                | None -> true
              in
              if not gex_ok then None
              else begin
              let vrp = (iv -. rv) *. 100.0 in

              if Float.(vrp < config.vrp_put_threshold) then None
              else begin
                let tau = Float.of_int config.target_dte_days /. 365.0 in
                let strike = spot *. (1.0 -. config.delta_target *. iv *. Float.sqrt tau *. 2.0) in

                let bs_params = Sibyl_pricing.Black_scholes.{
                  spot; strike; tte = tau; vol = iv; rate = 0.05;
                  option_type = Put
                } in
                let premium_cents = match Sibyl_pricing.Black_scholes.price bs_params with
                  | Ok px -> Float.to_int (px *. 100.0 *. sizing)
                  | Error _ -> 0
                in

                if premium_cents < 25 then None
                else begin
                  let structure = if Float.(vrp >= config.vrp_spread_threshold)
                    then "spread" else "put" in
                  let (_expiry_str, expiry_date) = Covered_call_strategy.target_expiry_date
                    ~dte_days:config.target_dte_days in
                  Some Strategy_intf.{
                    instrument = Option {
                      underlying = omd.ticker;
                      strike_cents = int_of_float (strike *. 100.0);
                      expiry = expiry_date;
                      option_type = Put; style = American; multiplier = 100;
                      exchange = Alpaca;
                    };
                    side = Sell;
                    price_cents = premium_cents;
                    quantity = 1;
                    reason = sprintf "VRP: %s %s VRP=%.1f VIX=%.0f sizing=%.0f%% prem=%dc"
                      omd.ticker structure vrp vix_level (sizing *. 100.0) premium_cents;
                  }
                end
              end end
            end
          )
          |> fun sigs -> List.take sigs (config.max_positions - n_active)
        end
      end
    end
  in

  let on_fill (fill : fill) =
    (* VRP harvests vol risk premium by SELLING premium (puts/spreads), so
       Sell = open, Buy = close. Previously unguarded — close fills would
       overwrite entry with close-price garbage AND lock ticker forever. *)
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying | _ -> "" in
    if String.length ticker > 0 then
      match fill.side with
      | Sell ->
        if not (Hashtbl.mem active ticker) then
          Hashtbl.set active ~key:ticker ~data:{
            underlying = ticker; structure = "put";
            premium_received_cents = fill.price_cents * fill.quantity * 100;
            contracts = fill.quantity;
            opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
          }
      | Buy ->
        Hashtbl.remove active ticker
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active) in
    { delta = -0.25 *. n *. 100.0; gamma = -0.01 *. n *. 100.0;
      theta = n *. 3.0; vega = -0.15 *. n *. 100.0; rho = 0.0 }
  in

  { Strategy_intf.name = "vrp_harvest"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
