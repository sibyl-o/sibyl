(** Ratio spread strategy — asymmetric risk/reward.

    Sell 2x OTM puts + buy 1x ATM put (1:2 put ratio).
    Collects net credit if OTM premium × 2 > ATM premium.
    Max profit when underlying stays above short strike.
    Unlimited downside risk below the short strikes (naked exposure).

    Use case: strong bullish conviction with downside hedge.
    Only enter when IV rank > 60 (selling rich vol).

    Risk management: auto-close if underlying breaks below short strike. *)

open! Core
open Sibyl_contract.Instrument

type config =
  { long_delta : float        (** Long put delta target, default -0.40 *)
  ; short_delta : float       (** Short put delta target, default -0.20 *)
  ; iv_rank_min : float       (** Min IV rank, default 60 *)
  ; max_positions : int       (** Max concurrent ratios, default 2 *)
  ; min_credit_cents : int    (** Min net credit, default 30 *)
  }

let default_config =
  { long_delta = -0.40
  ; short_delta = -0.20
  ; iv_rank_min = 60.0
  ; max_positions = 2
  ; min_credit_cents = 30
  }

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active : (string, string) Hashtbl.t = Hashtbl.create (module String) ~size:4 in
  (* 1 Buy + 2 Sell = 3 legs per trade; roundtrip = 6 fills *)
  let legs_per_trade = 3 in
  let fills_counter : (string, int) Hashtbl.t = Hashtbl.create (module String) ~size:4 in

  let on_tick _orderbooks _regime =
    let stale = Stale_position_sweeper.purge_by_opened_at_string
      ~active
      ~max_age_days:Stale_position_sweeper.default_max_age_days
      () in
    List.iter stale ~f:(fun k -> Hashtbl.remove fills_counter k);
    let n_active = Hashtbl.length active in
    if n_active >= config.max_positions then []
    else begin
      let all_md = match Sibyl_ipc.Bridge.read_options_market_data bridge with
        | Ok (Some q) -> q.tickers | _ -> [] in
      let chains : (string, Sibyl_ipc.Message.options_chain_contract list) Hashtbl.t =
        let tbl = Hashtbl.create (module String) ~size:32 in
        (match Sibyl_ipc.Bridge.read_options_chain bridge with
         | Ok (Some q) -> List.iter q.tickers ~f:(fun t ->
             Hashtbl.set tbl ~key:t.underlying ~data:t.contracts) | _ -> ()); tbl in

      List.concat_map all_md ~f:(fun (omd : Sibyl_ipc.Message.options_market_data) ->
        let ticker = omd.ticker in
        if Hashtbl.mem active ticker then []
        else if Float.(omd.iv_rank < config.iv_rank_min) then []
        else match Hashtbl.find chains ticker with
          | None -> []
          | Some contracts ->
            (* Find long ATM put and short OTM puts *)
            let long_put = List.filter contracts ~f:(fun c ->
              String.equal c.contract_type "put"
              && Float.(Float.abs (c.delta -. config.long_delta) < 0.10)
              && Float.(c.ask > 0.0))
              |> List.sort ~compare:(fun a b ->
                Float.compare (Float.abs (a.delta -. config.long_delta))
                  (Float.abs (b.delta -. config.long_delta)))
              |> List.hd in
            let short_put = List.filter contracts ~f:(fun c ->
              String.equal c.contract_type "put"
              && Float.(Float.abs (c.delta -. config.short_delta) < 0.10)
              && Float.(c.bid > 0.0))
              |> List.sort ~compare:(fun a b ->
                Float.compare (Float.abs (a.delta -. config.short_delta))
                  (Float.abs (b.delta -. config.short_delta)))
              |> List.hd in
            match long_put, short_put with
            | Some lp, Some sp ->
              (* Both legs must share the same expiry *)
              if not (String.equal lp.expiry sp.expiry) then []
              else
              let net_credit = (2.0 *. sp.bid) -. lp.ask in
              if Float.(net_credit *. 100.0 < Float.of_int config.min_credit_cents) then []
              else begin
                let exp = (try Date.of_string sp.expiry with _ -> Date.today ~zone:Time_float.Zone.utc) in
                [
                  Strategy_intf.{ instrument = Option { underlying = ticker;
                    strike_cents = Float.to_int (lp.strike *. 100.0); expiry = exp;
                    option_type = Put; style = American; multiplier = 100; exchange = Alpaca; };
                    side = Buy; price_cents = Float.to_int (lp.ask *. 100.0); quantity = 1;
                    reason = sprintf "RATIO-BUY: %s @%.0f Δ=%.2f" ticker lp.strike lp.delta; };
                  Strategy_intf.{ instrument = Option { underlying = ticker;
                    strike_cents = Float.to_int (sp.strike *. 100.0); expiry = exp;
                    option_type = Put; style = American; multiplier = 100; exchange = Alpaca; };
                    side = Sell; price_cents = Float.to_int (sp.bid *. 100.0); quantity = 2;
                    reason = sprintf "RATIO-SELL: %s 2x@%.0f Δ=%.2f credit=$%.2f"
                      ticker sp.strike sp.delta net_credit; };
                ]
              end
            | _ -> []
      )
      |> fun sigs -> List.take sigs ((config.max_positions - n_active) * 2)
    end in

  let on_fill (fill : fill) =
    let t = match fill.instrument with Option { underlying; _ } -> underlying | _ -> "" in
    if String.length t > 0 then begin
      let count = Hashtbl.find fills_counter t |> Option.value ~default:0 in
      let new_count = count + 1 in
      if new_count >= 2 * legs_per_trade then begin
        Hashtbl.remove active t;
        Hashtbl.remove fills_counter t
      end else begin
        Hashtbl.set fills_counter ~key:t ~data:new_count;
        if not (Hashtbl.mem active t) then
          Hashtbl.set active ~key:t
            ~data:(Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc))
      end
    end in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active) in
    Sibyl_contract.Greeks.{ delta = n *. 0.20 *. 100.0; gamma = n *. (-0.003) *. 100.0;
      theta = n *. 2.0; vega = n *. (-5.0); rho = 0.0; } in

  { Strategy_intf.name = "ratio_spread"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
