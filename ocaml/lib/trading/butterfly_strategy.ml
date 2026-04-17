(** Butterfly spread strategy — defined-risk range-bound income.

    Buy 1 lower strike + Sell 2 ATM + Buy 1 higher strike.
    All same expiry, same type (put butterfly or call butterfly).
    Max profit when underlying pins at center strike at expiry.
    Lower margin requirement than iron condor.

    SOTA:
    - Center strike = ATM (or slightly OTM for directional bias)
    - Wing width = $5-10 depending on underlying price
    - DTE: 30-45 days
    - IV rank > 40 (want elevated vol to sell)
    - Close at 25% profit or 21 DTE *)

open! Core
open Sibyl_contract.Instrument

type config =
  { wing_width_dollars : float (** Width between center and wing, default 5.0 *)
  ; target_dte : int           (** Target DTE, default 35 *)
  ; iv_rank_min : float        (** Min IV rank, default 40 *)
  ; max_positions : int        (** Max concurrent butterflies, default 3 *)
  ; profit_target_pct : float  (** Close at this % profit, default 0.25 *)
  ; min_credit_cents : int     (** Min net debit for the fly, default 30 *)
  }

let default_config =
  { wing_width_dollars = 5.0
  ; target_dte = 35
  ; iv_rank_min = 40.0
  ; max_positions = 3
  ; profit_target_pct = 0.25
  ; min_credit_cents = 30
  }

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active : (string, string) Hashtbl.t =
    Hashtbl.create (module String) ~size:8
  in
  (* Fill counter — remove ticker after roundtrip (3 open + 3 close = 6 fills).
     Prevents "ticker locked forever" bug where close fills didn't clear state. *)
  let legs_per_trade = 3 in
  let fills_counter : (string, int) Hashtbl.t =
    Hashtbl.create (module String) ~size:8
  in

  let on_tick _orderbooks _regime =
    (* Purge stale positions held past expiration — fills-counter won't
       clear them if no close fills arrived. *)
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
              let center_strike = Float.round_nearest spot in
              let lower_strike = center_strike -. config.wing_width_dollars in
              let upper_strike = center_strike +. config.wing_width_dollars in

              (* Find puts at each strike *)
              let find_put strike =
                List.filter contracts ~f:(fun c ->
                  String.equal c.contract_type "put"
                  && Float.(Float.abs (c.strike -. strike) < 1.0))
                |> List.sort ~compare:(fun a b ->
                  Float.compare (Float.abs (a.strike -. strike)) (Float.abs (b.strike -. strike)))
                |> List.hd
              in

              match find_put lower_strike, find_put center_strike, find_put upper_strike with
              | Some lower, Some center, Some upper ->
                (* All 3 legs must share the same expiry *)
                if not (String.equal lower.expiry center.expiry
                        && String.equal center.expiry upper.expiry) then []
                else
                (* Butterfly debit = lower.ask + upper.ask - 2 * center.bid *)
                let debit = lower.ask +. upper.ask -. (2.0 *. center.bid) in
                let debit_cents = Float.to_int (debit *. 100.0) in
                if debit_cents < config.min_credit_cents then []
                else begin
                  let exp = (try Date.of_string center.expiry
                    with _ -> Date.today ~zone:Time_float.Zone.utc) in
                  [
                    (* Buy lower wing *)
                    Strategy_intf.{
                      instrument = Option {
                        underlying = ticker;
                        strike_cents = Float.to_int (lower.strike *. 100.0);
                        expiry = exp; option_type = Put; style = American;
                        multiplier = 100; exchange = Alpaca;
                      };
                      side = Buy; price_cents = Float.to_int (lower.ask *. 100.0);
                      quantity = 1;
                      reason = sprintf "FLY-BUY-LOW: %s @%.0f" ticker lower.strike;
                    };
                    (* Sell 2x center *)
                    Strategy_intf.{
                      instrument = Option {
                        underlying = ticker;
                        strike_cents = Float.to_int (center.strike *. 100.0);
                        expiry = exp; option_type = Put; style = American;
                        multiplier = 100; exchange = Alpaca;
                      };
                      side = Sell; price_cents = Float.to_int (center.bid *. 100.0);
                      quantity = 2;
                      reason = sprintf "FLY-SELL-MID: %s 2x@%.0f" ticker center.strike;
                    };
                    (* Buy upper wing *)
                    Strategy_intf.{
                      instrument = Option {
                        underlying = ticker;
                        strike_cents = Float.to_int (upper.strike *. 100.0);
                        expiry = exp; option_type = Put; style = American;
                        multiplier = 100; exchange = Alpaca;
                      };
                      side = Buy; price_cents = Float.to_int (upper.ask *. 100.0);
                      quantity = 1;
                      reason = sprintf "FLY-BUY-HIGH: %s @%.0f debit=%dc" ticker upper.strike debit_cents;
                    };
                  ]
                end
              | _ -> []
            end
        end
      )
      |> fun sigs -> List.take sigs ((config.max_positions - n_active) * 3)
    end
  in

  let on_fill (fill : fill) =
    (* Butterfly has 3 legs per trade. Roundtrip = 6 fills (3 open + 3 close).
       On first fill: OPEN, record. On fill count == 2×legs: CLOSE complete, remove. *)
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
      delta = 0.0; gamma = n *. (-0.005) *. 100.0;
      theta = n *. 1.0; vega = n *. (-3.0); rho = 0.0;
    }
  in

  { Strategy_intf.name = "butterfly"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
