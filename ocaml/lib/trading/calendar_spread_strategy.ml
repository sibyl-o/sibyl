(** Calendar spread strategy — harvest time decay differential.

    Sells near-term option + buys same-strike far-term option.
    Near-term theta decays faster → net positive theta.
    Profits when underlying stays near the strike.

    SOTA:
    - Short ~30 DTE, Long ~60 DTE (same strike, same type)
    - ATM strikes for maximum vega exposure
    - IV rank > 30 (want elevated vol for premium)
    - Close at 25% profit or when near-term hits 10 DTE

    The strategy is inherently LONG vega — benefits from vol increase.
    Loses if vol drops or underlying moves sharply away from strike. *)

open! Core
open Sibyl_contract.Instrument

type config =
  { near_dte_target : int      (** Near-term DTE, default 30 *)
  ; far_dte_target : int       (** Far-term DTE, default 60 *)
  ; iv_rank_min : float        (** Min IV rank, default 30 *)
  ; max_positions : int        (** Max concurrent calendars, default 3 *)
  ; profit_target_pct : float  (** Close at this % profit, default 0.25 *)
  ; max_debit_cents : int     (** Max net debit — reject if spread costs more, default 200 *)
  }

let default_config =
  { near_dte_target = 30
  ; far_dte_target = 60
  ; iv_rank_min = 30.0
  ; max_positions = 3
  ; profit_target_pct = 0.25
  ; max_debit_cents = 200
  }

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active : (string, string) Hashtbl.t =  (* ticker → opened_at *)
    Hashtbl.create (module String) ~size:8
  in
  (* Fill counter: calendar has 2 legs per trade; roundtrip = 4 fills *)
  let legs_per_trade = 2 in
  let fills_counter : (string, int) Hashtbl.t =
    Hashtbl.create (module String) ~size:8
  in

  let on_tick _orderbooks _regime =
    (* Purge stale positions — fills-counter won't clear held-to-expiration *)
    let stale = Stale_position_sweeper.purge_by_opened_at_string
      ~active
      ~max_age_days:Stale_position_sweeper.default_max_age_days
      () in
    List.iter stale ~f:(fun k -> Hashtbl.remove fills_counter k);
    let n_active = Hashtbl.length active in
    if n_active >= config.max_positions then []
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

      List.concat_map all_market_data ~f:(fun (omd : Sibyl_ipc.Message.options_market_data) ->
        let ticker = omd.ticker in
        if Hashtbl.mem active ticker then []
        else if Float.(omd.iv_rank < config.iv_rank_min) then []
        else begin
          match Hashtbl.find chain_data ticker with
          | None -> []
          | Some contracts ->
            let spot = Float.of_int omd.spot_price_cents /. 100.0 in
            if Float.(spot <= 0.0) then []
            else begin
              (* Find near-term ATM put (sell) and far-term ATM put at same strike (buy) *)
              let today = Date.today ~zone:Time_float.Zone.utc in
              let near_target = Date.add_days today config.near_dte_target in
              let far_target = Date.add_days today config.far_dte_target in

              let near_puts = List.filter contracts ~f:(fun c ->
                String.equal c.contract_type "put"
                && Float.(Float.abs (c.delta +. 0.40) < 0.15)
                && Float.(c.bid > 0.30)
                && (match (try Some (Date.of_string c.expiry) with _ -> None) with
                    | Some d -> Int.abs (Date.diff d near_target) < 10
                    | None -> false))
                |> List.sort ~compare:(fun a b ->
                  let da = match (try Some (Date.of_string a.expiry) with _ -> None) with
                    | Some d -> Int.abs (Date.diff d near_target) | None -> 999 in
                  let db = match (try Some (Date.of_string b.expiry) with _ -> None) with
                    | Some d -> Int.abs (Date.diff d near_target) | None -> 999 in
                  Int.compare da db) in

              let far_puts = List.filter contracts ~f:(fun c ->
                String.equal c.contract_type "put"
                && Float.(c.ask > 0.0)
                && (match (try Some (Date.of_string c.expiry) with _ -> None) with
                    | Some d -> Int.abs (Date.diff d far_target) < 15
                    | None -> false)) in

              match List.hd near_puts with
              | None -> []
              | Some near ->
                (* Find far-term at SAME strike. Calendar spreads are
                   same-strike by definition; a near-strike-but-not-equal
                   match is actually a diagonal with different risk. *)
                let far_same_strike = List.filter far_puts ~f:(fun c ->
                  Float.(Float.abs (c.strike -. near.strike) < 0.01)) in
                let far_opt = List.hd far_same_strike in
                match far_opt with
                | None -> []  (* no same-strike far leg available — skip *)
                | Some far ->
                  let net_debit = Float.to_int ((far.ask -. near.bid) *. 100.0) in
                  if net_debit > config.max_debit_cents then []
                  else begin
                    let near_exp = (try Date.of_string near.expiry
                      with _ -> today) in
                    let far_exp = (try Date.of_string far.expiry
                      with _ -> today) in
                    [
                      Strategy_intf.{
                        instrument = Option {
                          underlying = ticker;
                          strike_cents = Float.to_int (near.strike *. 100.0);
                          expiry = near_exp;
                          option_type = Put; style = American; multiplier = 100;
                          exchange = Alpaca;
                        };
                        side = Sell;
                        price_cents = Float.to_int (near.bid *. 100.0);
                        quantity = 1;
                        reason = sprintf "CAL-SELL: %s %s near=%.0fDTE bid=$%.2f"
                          ticker near.occ_symbol
                          (Float.of_int (Date.diff near_exp today)) near.bid;
                      };
                      Strategy_intf.{
                        instrument = Option {
                          underlying = ticker;
                          strike_cents = Float.to_int (far.strike *. 100.0);
                          expiry = far_exp;
                          option_type = Put; style = American; multiplier = 100;
                          exchange = Alpaca;
                        };
                        side = Buy;
                        price_cents = Float.to_int (far.ask *. 100.0);
                        quantity = 1;
                        reason = sprintf "CAL-BUY: %s %s far=%.0fDTE ask=$%.2f"
                          ticker far.occ_symbol
                          (Float.of_int (Date.diff far_exp today)) far.ask;
                      };
                    ]
                  end
            end
        end
      )
      |> fun sigs -> List.take sigs ((config.max_positions - n_active) * 2)
    end
  in

  let on_fill (fill : fill) =
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying | _ -> "" in
    if String.length ticker > 0 then begin
      let count = Hashtbl.find fills_counter ticker |> Option.value ~default:0 in
      let new_count = count + 1 in
      if new_count >= 2 * legs_per_trade then begin
        Hashtbl.remove active ticker;
        Hashtbl.remove fills_counter ticker
      end else begin
        Hashtbl.set fills_counter ~key:ticker ~data:new_count;
        if not (Hashtbl.mem active ticker) then
          Hashtbl.set active ~key:ticker
            ~data:(Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc))
      end
    end
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active) in
    Sibyl_contract.Greeks.{
      delta = 0.0; gamma = 0.0;
      theta = n *. 2.0;  (* net positive theta from near-term decay *)
      vega = n *. 5.0;   (* long vega — benefits from vol increase *)
      rho = 0.0;
    }
  in

  { Strategy_intf.name = "calendar_spread"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
