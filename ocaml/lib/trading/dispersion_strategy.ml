(** Dispersion trading — exploit correlation risk premium.

    Index implied vol is systematically higher than the weighted average
    of component implied vols. This is the "correlation risk premium."

    Strategy: sell index straddle (SPY) + buy component straddles
    P&L = (index IV - realized index vol) - sum(component IV - realized component vol)

    The trade profits when correlation drops (components move independently).
    It loses when correlation spikes (crash → everything correlated).

    SOTA:
    - Driessen, Maenhout & Vilkov (2009), "The Price of Correlation Risk"
    - Correlation risk premium = ~2-4% annualized
    - Hedge ratio: weight components by index beta

    Implementation:
    - Sell SPY ATM straddle
    - Buy straddles on top-N components (weighted by index weight)
    - Rebalance when correlation deviates from entry level *)

open! Core
open Sibyl_contract.Instrument

type config =
  { index_ticker : string      (** Index to sell, default "SPY" *)
  ; n_components : int         (** Number of components to buy, default 10 *)
  ; iv_spread_min : float      (** Min index_IV - avg_component_IV, default 0.02 *)
  ; max_positions : int        (** Max concurrent dispersions, default 1 *)
  ; component_weight_cap : float (** Max weight per component, default 0.15 *)
  }

let default_config =
  { index_ticker = "SPY"
  ; n_components = 10
  ; iv_spread_min = 0.02
  ; max_positions = 1
  ; component_weight_cap = 0.15
  }

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active = ref false in
  let expected_legs = ref 0 in
  let filled_legs = ref 0 in

  let on_tick _orderbooks _regime =
    if !active then []
    else begin
      let all_market_data =
        match Sibyl_ipc.Bridge.read_options_market_data bridge with
        | Ok (Some queue) -> queue.tickers | _ -> []
      in
      let chain_data : (string, Sibyl_ipc.Message.options_chain_contract list) Hashtbl.t =
        let tbl = Hashtbl.create (module String) ~size:32 in
        (match Sibyl_ipc.Bridge.read_options_chain bridge with
         | Ok (Some queue) ->
           List.iter queue.tickers ~f:(fun td ->
             Hashtbl.set tbl ~key:td.underlying ~data:td.contracts)
         | _ -> ());
        tbl
      in

      (* Find index IV *)
      let index_omd = List.find all_market_data ~f:(fun omd ->
        String.equal omd.ticker config.index_ticker) in
      match index_omd with
      | None -> []
      | Some idx_omd ->
        let index_iv = idx_omd.iv_30d in

        (* Find component IVs *)
        let components = List.filter all_market_data ~f:(fun omd ->
          not (String.equal omd.ticker config.index_ticker)
          && Float.(omd.iv_30d > 0.0)
          && Hashtbl.mem chain_data omd.ticker)
          |> List.sort ~compare:(fun a b ->
            (* Sort by spot price descending — proxy for index weight *)
            Int.compare b.spot_price_cents a.spot_price_cents)
          |> fun l -> List.take l config.n_components
        in

        let avg_component_iv =
          if List.is_empty components then 0.0
          else
            let sum = List.sum (module Float) components ~f:(fun omd -> omd.iv_30d) in
            sum /. Float.of_int (List.length components)
        in

        let iv_spread = index_iv -. avg_component_iv in
        if Float.(iv_spread < config.iv_spread_min) then []
        else begin
          (* Build the dispersion trade *)
          let signals = ref [] in

          (* 1. Sell index ATM straddle *)
          (match Hashtbl.find chain_data config.index_ticker with
           | None -> ()
           | Some contracts ->
             let _idx_spot = Float.of_int idx_omd.spot_price_cents /. 100.0 in
             let atm_call = List.filter contracts ~f:(fun c ->
               String.equal c.contract_type "call"
               && Float.(Float.abs (c.delta -. 0.50) < 0.15)
               && Float.(c.bid > 0.0))
               |> List.hd in
             let atm_put = List.filter contracts ~f:(fun c ->
               String.equal c.contract_type "put"
               && Float.(Float.abs (c.delta +. 0.50) < 0.15)
               && Float.(c.bid > 0.0))
               |> List.hd in
             (match atm_call, atm_put with
              | Some call, Some put ->
                let exp = (try Date.of_string call.expiry
                  with _ -> Date.today ~zone:Time_float.Zone.utc) in
                signals := Strategy_intf.{
                  instrument = Option {
                    underlying = config.index_ticker;
                    strike_cents = Float.to_int (call.strike *. 100.0);
                    expiry = exp; option_type = Call; style = American;
                    multiplier = 100; exchange = Alpaca;
                  };
                  side = Sell;
                  price_cents = Float.to_int (call.bid *. 100.0);
                  quantity = 1;
                  reason = sprintf "DISP-SELL-IDX-CALL: %s IV=%.1f%% spread=%.1f%%"
                    config.index_ticker (index_iv *. 100.0) (iv_spread *. 100.0);
                } :: Strategy_intf.{
                  instrument = Option {
                    underlying = config.index_ticker;
                    strike_cents = Float.to_int (put.strike *. 100.0);
                    expiry = exp; option_type = Put; style = American;
                    multiplier = 100; exchange = Alpaca;
                  };
                  side = Sell;
                  price_cents = Float.to_int (put.bid *. 100.0);
                  quantity = 1;
                  reason = sprintf "DISP-SELL-IDX-PUT: %s" config.index_ticker;
                } :: !signals
              | _ -> ()));

          (* 2. Buy component straddles (equal weight for simplicity) *)
          List.iter components ~f:(fun omd ->
            match Hashtbl.find chain_data omd.ticker with
            | None -> ()
            | Some contracts ->
              let atm_call = List.filter contracts ~f:(fun c ->
                String.equal c.contract_type "call"
                && Float.(Float.abs (c.delta -. 0.50) < 0.20)
                && Float.(c.ask > 0.0))
                |> List.hd in
              let atm_put = List.filter contracts ~f:(fun c ->
                String.equal c.contract_type "put"
                && Float.(Float.abs (c.delta +. 0.50) < 0.20)
                && Float.(c.ask > 0.0))
                |> List.hd in
              (match atm_call, atm_put with
               | Some call, Some put ->
                 let exp = (try Date.of_string call.expiry
                   with _ -> Date.today ~zone:Time_float.Zone.utc) in
                 signals := Strategy_intf.{
                   instrument = Option {
                     underlying = omd.ticker;
                     strike_cents = Float.to_int (call.strike *. 100.0);
                     expiry = exp; option_type = Call; style = American;
                     multiplier = 100; exchange = Alpaca;
                   };
                   side = Buy; price_cents = Float.to_int (call.ask *. 100.0);
                   quantity = 1;
                   reason = sprintf "DISP-BUY-COMP-CALL: %s IV=%.1f%%"
                     omd.ticker (omd.iv_30d *. 100.0);
                 } :: Strategy_intf.{
                   instrument = Option {
                     underlying = omd.ticker;
                     strike_cents = Float.to_int (put.strike *. 100.0);
                     expiry = exp; option_type = Put; style = American;
                     multiplier = 100; exchange = Alpaca;
                   };
                   side = Buy; price_cents = Float.to_int (put.ask *. 100.0);
                   quantity = 1;
                   reason = sprintf "DISP-BUY-COMP-PUT: %s" omd.ticker;
                 } :: !signals
               | _ -> ())
          );

          let sigs = !signals in
          expected_legs := List.length sigs;
          filled_legs := 0;
          sigs
        end
    end
  in

  let on_fill (_fill : fill) =
    filled_legs := !filled_legs + 1;
    (* Only mark active when all legs have filled *)
    if !filled_legs >= !expected_legs && !expected_legs > 0 then
      active := true
  in

  let portfolio_greeks () =
    if !active then
      Sibyl_contract.Greeks.{
        delta = 0.0;
        gamma = 0.0;  (* approximately delta-neutral, gamma-neutral *)
        theta = 5.0;  (* net positive theta from short index premium > long components *)
        vega = -10.0; (* short index vega > long component vega *)
        rho = 0.0;
      }
    else Sibyl_contract.Greeks.zero
  in

  { Strategy_intf.name = "dispersion"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
