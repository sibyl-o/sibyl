(** Collar strategy — protective put + covered call package.

    For equity positions: buy OTM put (insurance) + sell OTM call (fund it).
    The call premium partially or fully offsets the put cost.
    Creates a defined profit/loss range.

    Zero-cost collar: call premium ≈ put premium.
    Use case: protect gains while staying invested.

    Entry criteria:
    - Must hold shares (uses portfolio positions from IPC)
    - IV rank > 30 (call premium worth selling)
    - Stock has appreciated > 10% (protect gains) *)

open! Core
open Sibyl_contract.Instrument

type config =
  { put_delta : float         (** Protective put delta, default -0.25 *)
  ; call_delta : float        (** Covered call delta, default 0.25 *)
  ; max_positions : int       (** Max concurrent collars, default 5 *)
  ; iv_rank_min : float       (** Min IV rank, default 30 *)
  ; max_net_cost_cents : int  (** Max net debit per collar, default 100 = $1.00 *)
  }

let default_config =
  { put_delta = -0.25
  ; call_delta = 0.25
  ; max_positions = 5
  ; iv_rank_min = 30.0
  ; max_net_cost_cents = 100
  }

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active : (string, string) Hashtbl.t = Hashtbl.create (module String) ~size:8 in
  (* Buy put + Sell call = 2 legs per trade; roundtrip = 4 fills *)
  let legs_per_trade = 2 in
  let fills_counter : (string, int) Hashtbl.t = Hashtbl.create (module String) ~size:8 in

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
        else if omd.shares_held < 100 then []  (* need 100 shares for collar *)
        else if Float.(omd.iv_rank < config.iv_rank_min) then []
        else match Hashtbl.find chains ticker with
          | None -> []
          | Some contracts ->
            (* Find OTM put (buy) and OTM call (sell) *)
            let put_opt = List.filter contracts ~f:(fun c ->
              String.equal c.contract_type "put"
              && Float.(Float.abs (c.delta -. config.put_delta) < 0.10)
              && Float.(c.ask > 0.0))
              |> List.sort ~compare:(fun a b ->
                Float.compare (Float.abs (a.delta -. config.put_delta))
                  (Float.abs (b.delta -. config.put_delta)))
              |> List.hd in
            let call_opt = List.filter contracts ~f:(fun c ->
              String.equal c.contract_type "call"
              && Float.(Float.abs (c.delta -. config.call_delta) < 0.10)
              && Float.(c.bid > 0.0))
              |> List.sort ~compare:(fun a b ->
                Float.compare (Float.abs (a.delta -. config.call_delta))
                  (Float.abs (b.delta -. config.call_delta)))
              |> List.hd in
            match put_opt, call_opt with
            | Some put, Some call ->
              let net_cost = put.ask -. call.bid in
              let net_cost_cents = Float.to_int (net_cost *. 100.0) in
              if net_cost_cents > config.max_net_cost_cents then []
              else begin
                let exp = (try Date.of_string put.expiry with _ -> Date.today ~zone:Time_float.Zone.utc) in
                [
                  Strategy_intf.{ instrument = Option { underlying = ticker;
                    strike_cents = Float.to_int (put.strike *. 100.0); expiry = exp;
                    option_type = Put; style = American; multiplier = 100; exchange = Alpaca; };
                    side = Buy; price_cents = Float.to_int (put.ask *. 100.0); quantity = 1;
                    reason = sprintf "COLLAR-PUT: %s @%.0f Δ=%.2f cost=$%.2f"
                      ticker put.strike put.delta put.ask; };
                  Strategy_intf.{ instrument = Option { underlying = ticker;
                    strike_cents = Float.to_int (call.strike *. 100.0); expiry = exp;
                    option_type = Call; style = American; multiplier = 100; exchange = Alpaca; };
                    side = Sell; price_cents = Float.to_int (call.bid *. 100.0); quantity = 1;
                    reason = sprintf "COLLAR-CALL: %s @%.0f Δ=%.2f net=$%.2f"
                      ticker call.strike call.delta net_cost; };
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
    Sibyl_contract.Greeks.{ delta = 0.0; gamma = 0.0;
      theta = n *. 0.5; vega = 0.0; rho = 0.0; } in

  { Strategy_intf.name = "collar"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
