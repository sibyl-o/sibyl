(** Earnings straddle strategy — buy volatility before earnings announcements.

    IV typically inflates 5-10 days before earnings as uncertainty increases.
    This strategy buys ATM straddles before the event and closes after:
    - Entry: 5-7 trading days before earnings
    - Exit: close within 1 day after announcement
    - Edge: actual move > implied move (straddle cost)

    SOTA references:
    - Ni, Pan & Poteshman (2008), "Volatility Information Trading in the Option Market"
    - Xing, Zhang & Zhao (2010), "What Does the Individual Option Volatility Smirk Tell Us?"
    - Earnings implied move = straddle price / spot price

    The strategy is selective:
    - Only trades when IV rank < 50 (vol is relatively cheap pre-earnings)
    - Avoids stocks with very high IV (already priced in)
    - Sizes by Kelly: expected move vs straddle cost *)

open! Core
open Sibyl_contract.Instrument

type config =
  { entry_days_before : int    (** Days before earnings to enter, default 5 *)
  ; exit_days_after : int      (** Days after earnings to exit, default 1 *)
  ; iv_rank_max : float        (** Max IV rank to enter (want cheap vol), default 50 *)
  ; min_implied_move_pct : float (** Min implied move %, default 0.03 = 3% *)
  ; max_straddle_cost_pct : float (** Max straddle as % of spot, default 0.08 *)
  ; max_positions : int        (** Max concurrent earnings plays, default 5 *)
  }

let default_config =
  { entry_days_before = 5
  ; exit_days_after = 1
  ; iv_rank_max = 50.0
  ; min_implied_move_pct = 0.03
  ; max_straddle_cost_pct = 0.08
  ; max_positions = 5
  }

type earnings_position =
  { underlying : string
  ; entry_iv : float
  ; straddle_cost_cents : int
  ; implied_move_pct : float
  ; earnings_date : string
  ; opened_at : string
  }

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active : (string, earnings_position) Hashtbl.t =
    Hashtbl.create (module String) ~size:16
  in

  let on_tick _orderbooks _regime =
    let _stale = Stale_position_sweeper.purge_by_field
      ~active ~get_opened_at:(fun ep -> ep.opened_at)
      ~max_age_days:Stale_position_sweeper.default_max_age_days () in
    let n_active = Hashtbl.length active in
    if n_active >= config.max_positions then []
    else begin
      (* Read earnings calendar from IPC — only trade near confirmed earnings *)
      let earnings_dates : (string, int) Hashtbl.t =
        let tbl = Hashtbl.create (module String) ~size:32 in
        (match Sibyl_ipc.Bridge.read_earnings_calendar bridge with
         | Ok (Some cal) ->
           let today = Date.today ~zone:Time_float.Zone.utc in
           List.iter cal.earnings ~f:(fun e ->
             try
               let edate = Date.of_string e.date in
               let days = Date.diff edate today in
               if days > 0 then  (* only future earnings *)
                 Hashtbl.set tbl ~key:e.ticker ~data:days
             with _ -> ())
         | _ -> ());
        tbl
      in
      if Hashtbl.is_empty earnings_dates then []  (* no earnings data = no trades *)
      else begin

      (* Read market data for IV rank + earnings info *)
      let all_market_data =
        match Sibyl_ipc.Bridge.read_options_market_data bridge with
        | Ok (Some queue) -> queue.tickers | _ -> []
      in

      (* Read chain for straddle pricing *)
      let chain_data : (string, Sibyl_ipc.Message.options_chain_contract list) Hashtbl.t =
        let tbl = Hashtbl.create (module String) ~size:32 in
        (match Sibyl_ipc.Bridge.read_options_chain bridge with
         | Ok (Some queue) ->
           List.iter queue.tickers ~f:(fun td ->
             Hashtbl.set tbl ~key:td.underlying ~data:td.contracts)
         | _ -> ());
        tbl
      in

      (* Find earnings candidates: upcoming earnings, IV rank < max, have chain data *)
      List.concat_map all_market_data ~f:(fun (omd : Sibyl_ipc.Message.options_market_data) ->
        let ticker = omd.ticker in
        if Hashtbl.mem active ticker then []
        (* Gate: must have upcoming earnings within entry window *)
        else match Hashtbl.find earnings_dates ticker with
        | None -> []  (* no earnings = skip *)
        | Some days_to_earnings ->
        if days_to_earnings > config.entry_days_before then []  (* too far out *)
        else if Float.(omd.iv_rank > config.iv_rank_max) then []
        else begin
          let spot = Float.of_int omd.spot_price_cents /. 100.0 in
          if Float.(spot <= 0.0) then []
          else
            match Hashtbl.find chain_data ticker with
            | None -> []
            | Some contracts ->
              (* Find ATM straddle *)
              let atm_call = List.filter contracts ~f:(fun c ->
                String.equal c.contract_type "call"
                && Float.(Float.abs (c.delta -. 0.50) < 0.15)
                && Float.(c.ask > 0.0))
                |> List.sort ~compare:(fun a b ->
                  Float.compare (Float.abs (a.delta -. 0.50)) (Float.abs (b.delta -. 0.50)))
                |> List.hd in
              let atm_put = List.filter contracts ~f:(fun c ->
                String.equal c.contract_type "put"
                && Float.(Float.abs (c.delta +. 0.50) < 0.15)
                && Float.(c.ask > 0.0))
                |> List.sort ~compare:(fun a b ->
                  Float.compare (Float.abs (a.delta +. 0.50)) (Float.abs (b.delta +. 0.50)))
                |> List.hd in
              match atm_call, atm_put with
              | Some call, Some put ->
                (* Enforce SAME strike + SAME expiry. Otherwise it's a
                   strangle masquerading as a straddle with different
                   break-even dynamics. *)
                if not (Float.(Float.abs (call.strike -. put.strike) < 0.01))
                   || not (String.equal call.expiry put.expiry) then []
                else
                let straddle_cost = call.ask +. put.ask in
                let implied_move = straddle_cost /. spot in
                if Float.(implied_move < config.min_implied_move_pct) then []
                else if Float.(implied_move > config.max_straddle_cost_pct) then []
                else begin
                  let call_expiry = (try Date.of_string call.expiry
                    with _ -> Date.today ~zone:Time_float.Zone.utc) in
                  let put_expiry = (try Date.of_string put.expiry
                    with _ -> Date.today ~zone:Time_float.Zone.utc) in
                  [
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
                      reason = sprintf "EARN-CALL: %s IVR=%.0f move=%.1f%% cost=$%.2f"
                        ticker omd.iv_rank (implied_move *. 100.0) straddle_cost;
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
                      reason = sprintf "EARN-PUT: %s IVR=%.0f move=%.1f%% cost=$%.2f"
                        ticker omd.iv_rank (implied_move *. 100.0) straddle_cost;
                    };
                  ]
                end
              | _ -> []
        end
      )
      |> fun sigs -> List.take sigs ((config.max_positions - n_active) * 2)
      end  (* earnings_dates not empty *)
    end  (* n_active < max_positions *)
  in

  let on_fill (fill : fill) =
    (* Earnings straddle: opens by BUYING (debit), closes by SELLING.
       Side-aware: Buy on !mem = open; Sell = close, remove. *)
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying | _ -> "" in
    if String.length ticker > 0 then
      match fill.side with
      | Buy ->
        if not (Hashtbl.mem active ticker) then
          Hashtbl.set active ~key:ticker ~data:{
            underlying = ticker; entry_iv = 0.0;
            straddle_cost_cents = fill.price_cents * 100;
            implied_move_pct = 0.0; earnings_date = "";
            opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
          }
      | Sell ->
        Hashtbl.remove active ticker
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active) in
    Sibyl_contract.Greeks.{
      delta = 0.0; gamma = n *. 0.008 *. 100.0;
      theta = n *. (-3.0); vega = n *. 8.0; rho = 0.0;
    }
  in

  { Strategy_intf.name = "earnings_straddle"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
