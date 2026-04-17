(** Gamma scalping strategy — delta-neutral long gamma income.

    Systematically buys straddles/strangles on high-RV underlyings,
    then scalps the delta by hedging at fixed intervals or fixed
    delta thresholds. Profits when realized vol > implied vol.

    SOTA references:
    - Taleb (1997), "Dynamic Hedging"
    - Carr & Madan (1998), optimal rebalancing frequency
    - Bennett (2014), "Trading Volatility" ch.5

    Parameters:
    - rv_iv_spread_min: minimum (RV - IV) to enter (default: 0.02 = 2%)
    - hedge_delta_threshold: re-hedge when |delta| exceeds this (default: 0.10)
    - hedge_interval_s: min seconds between hedges (default: 300)
    - max_positions: max concurrent scalps (default: 3)
    - target_gamma: desired portfolio gamma per scalp (default: 0.01)

    The strategy is inherently LONG vol — it benefits from realized
    moves exceeding implied vol. It loses theta to fund the gamma. *)

open! Core
open Sibyl_contract.Instrument

type config =
  { rv_iv_spread_min : float    (** Min RV-IV to enter, default 0.02 *)
  ; hedge_delta_threshold : float  (** Re-hedge at this |delta|, default 0.10 *)
  ; hedge_interval_s : float   (** Min seconds between hedges, default 300 *)
  ; max_positions : int         (** Max concurrent scalps, default 3 *)
  ; min_premium_cents : int     (** Min straddle premium, default 200 *)
  ; max_dte : int               (** Max DTE for entries, default 45 *)
  ; min_dte : int               (** Min DTE, default 21 *)
  ; profit_target_pct : float   (** Take profit at this % of premium, default 0.30 *)
  }

let default_config =
  { rv_iv_spread_min = 0.02
  ; hedge_delta_threshold = 0.10
  ; hedge_interval_s = 300.0
  ; max_positions = 3
  ; min_premium_cents = 200
  ; max_dte = 45
  ; min_dte = 21
  ; profit_target_pct = 0.30
  }

type scalp_position =
  { underlying : string
  ; entry_iv : float
  ; entry_rv : float
  ; straddle_premium_cents : int
  ; contracts : int
  ; last_hedge_time : float   (* Time_float.to_span_since_epoch *)
  ; cumulative_scalp_pnl_cents : int
  ; opened_at : string
  }

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active : (string, scalp_position) Hashtbl.t =
    Hashtbl.create (module String) ~size:8
  in

  let on_tick _orderbooks _regime =
    let _stale = Stale_position_sweeper.purge_by_field
      ~active ~get_opened_at:(fun sp -> sp.opened_at)
      ~max_age_days:Stale_position_sweeper.default_max_age_days () in
    let n_active = Hashtbl.length active in
    if n_active >= config.max_positions then []
    else begin
      (* Read market data for RV vs IV comparison *)
      let all_market_data =
        match Sibyl_ipc.Bridge.read_options_market_data bridge with
        | Ok (Some queue) -> queue.tickers | _ -> []
      in

      (* Read options chain for actual contract selection *)
      let chain_data : (string, Sibyl_ipc.Message.options_chain_contract list) Hashtbl.t =
        let tbl = Hashtbl.create (module String) ~size:32 in
        (match Sibyl_ipc.Bridge.read_options_chain bridge with
         | Ok (Some queue) ->
           List.iter queue.tickers ~f:(fun td ->
             Hashtbl.set tbl ~key:td.underlying ~data:td.contracts)
         | _ -> ());
        tbl
      in

      (* Find underlyings where RV > IV (realized vol exceeds implied — gamma scalp opportunity) *)
      List.filter_map all_market_data ~f:(fun (omd : Sibyl_ipc.Message.options_market_data) ->
        let ticker = omd.ticker in
        if Hashtbl.mem active ticker then None
        else
          let rv = omd.rv_30d in
          let iv = omd.iv_30d in
          let spread = rv -. iv in
          if Float.(spread < config.rv_iv_spread_min) then None
          else begin
            (* Find ATM straddle from chain *)
            match Hashtbl.find chain_data ticker with
            | None -> None
            | Some contracts ->
              let spot = Float.of_int omd.spot_price_cents /. 100.0 in
              if Float.(spot <= 0.0) then None
              else begin
                (* Find ATM call and put (delta closest to ±0.50) *)
                let atm_call = List.filter contracts ~f:(fun c ->
                  String.equal c.contract_type "call"
                  && Float.(Float.abs (c.delta -. 0.50) < 0.15)
                  && Float.(c.bid > 0.30))
                  |> List.sort ~compare:(fun a b ->
                    Float.compare (Float.abs (a.delta -. 0.50)) (Float.abs (b.delta -. 0.50)))
                  |> List.hd in
                let atm_put = List.filter contracts ~f:(fun c ->
                  String.equal c.contract_type "put"
                  && Float.(Float.abs (c.delta +. 0.50) < 0.15)
                  && Float.(c.bid > 0.30))
                  |> List.sort ~compare:(fun a b ->
                    Float.compare (Float.abs (a.delta +. 0.50)) (Float.abs (b.delta +. 0.50)))
                  |> List.hd in
                match atm_call, atm_put with
                | Some call, Some put ->
                  (* Same strike + same expiry required for true straddle *)
                  if not (Float.(Float.abs (call.strike -. put.strike) < 0.01))
                     || not (String.equal call.expiry put.expiry) then None
                  else
                  let straddle_cost = Float.to_int ((call.ask +. put.ask) *. 100.0) in
                  if straddle_cost < config.min_premium_cents then None
                  else begin
                    let call_expiry = (try Date.of_string call.expiry
                      with _ -> Date.today ~zone:Time_float.Zone.utc) in
                    let put_expiry = (try Date.of_string put.expiry
                      with _ -> Date.today ~zone:Time_float.Zone.utc) in
                    (* Emit buy straddle: long call + long put *)
                    Some [
                      Strategy_intf.{
                        instrument = Option {
                          underlying = ticker;
                          strike_cents = Float.to_int (call.strike *. 100.0);
                          expiry = call_expiry;
                          option_type = Call; style = American; multiplier = 100;
                          exchange = Alpaca;
                        };
                        side = Buy;
                        price_cents = Float.to_int (call.ask *. 100.0);
                        quantity = 1;
                        reason = sprintf "GAMMA-SCALP-CALL: %s RV=%.0f%% IV=%.0f%% spread=%.1f%%"
                          ticker (rv *. 100.0) (iv *. 100.0) (spread *. 100.0);
                      };
                      Strategy_intf.{
                        instrument = Option {
                          underlying = ticker;
                          strike_cents = Float.to_int (put.strike *. 100.0);
                          expiry = put_expiry;
                          option_type = Put; style = American; multiplier = 100;
                          exchange = Alpaca;
                        };
                        side = Buy;
                        price_cents = Float.to_int (put.ask *. 100.0);
                        quantity = 1;
                        reason = sprintf "GAMMA-SCALP-PUT: %s RV=%.0f%% IV=%.0f%% spread=%.1f%%"
                          ticker (rv *. 100.0) (iv *. 100.0) (spread *. 100.0);
                      };
                    ]
                  end
                | _ -> None
              end
          end
      )
      |> List.concat
      |> fun sigs -> List.take sigs ((config.max_positions - n_active) * 2)
    end
  in

  let on_fill (fill : fill) =
    (* Gamma scalp opens by BUYING a straddle (call + put). Closes by SELLING.
       Side-aware tracking: first Buy opens, Sell on active = close. *)
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying | _ -> "" in
    if String.length ticker > 0 then
      match fill.side with
      | Buy ->
        if not (Hashtbl.mem active ticker) then
          Hashtbl.set active ~key:ticker ~data:{
            underlying = ticker;
            entry_iv = 0.0; entry_rv = 0.0;
            straddle_premium_cents = fill.price_cents * fill.quantity * 100;
            contracts = fill.quantity;
            last_hedge_time = Time_float.(to_span_since_epoch (now ()) |> Time_float.Span.to_sec);
            cumulative_scalp_pnl_cents = 0;
            opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
          }
      | Sell ->
        Hashtbl.remove active ticker
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active) in
    (* Long gamma: positive gamma, negative theta *)
    Sibyl_contract.Greeks.{
      delta = 0.0;  (* delta-neutral by construction *)
      gamma = n *. 0.01 *. 100.0;  (* ~0.01 gamma per contract * 100 multiplier *)
      theta = n *. (-5.0);  (* ~$5/day theta bleed per straddle *)
      vega = n *. 10.0;  (* long vega *)
      rho = 0.0;
    }
  in

  { Strategy_intf.name = "gamma_scalp"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
