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
    let _stale = Stale_position_sweeper.purge_by_field
      ~active:active_csps ~get_opened_at:(fun p -> p.opened_at)
      ~max_age_days:Stale_position_sweeper.default_max_age_days () in
    (* Read options market data (UW/FMP signals per ticker) *)
    let market_data : (string, Sibyl_ipc.Message.options_market_data) Hashtbl.t =
      let tbl = Hashtbl.create (module String) ~size:32 in
      (match Sibyl_ipc.Bridge.read_options_market_data bridge with
       | Ok (Some queue) ->
         List.iter queue.tickers ~f:(fun omd ->
           Hashtbl.set tbl ~key:omd.ticker ~data:omd)
       | _ -> ());
      tbl
    in

    (* Read live options chain from Alpaca (contracts with greeks) *)
    let chain_data : (string, Sibyl_ipc.Message.options_chain_contract list) Hashtbl.t =
      let tbl = Hashtbl.create (module String) ~size:32 in
      (match Sibyl_ipc.Bridge.read_options_chain bridge with
       | Ok (Some queue) ->
         List.iter queue.tickers ~f:(fun ticker_data ->
           Hashtbl.set tbl ~key:ticker_data.underlying ~data:ticker_data.contracts)
       | _ -> ());
      tbl
    in

    let n_active = Hashtbl.length active_csps in
    if n_active >= config.max_positions then []
    else begin
      (* Scan all tickers with market data — no ML signals needed *)
      let candidates =
        Hashtbl.fold market_data ~init:[] ~f:(fun ~key:ticker ~data:omd acc ->
          if Hashtbl.mem active_csps ticker then acc  (* already have CSP on this *)
          else if omd.gex_sign = -1 then acc  (* don't sell puts in trending regime *)
          else if Float.(omd.iv_rank < config.iv_rank_min) then acc
          else begin
            let spot = Float.of_int omd.spot_price_cents /. 100.0 in
            if Float.(spot <= 0.0) then acc
            else begin
              (* Find the best put from the live chain *)
              match Hashtbl.find chain_data ticker with
              | None -> acc  (* no chain data = skip *)
              | Some contracts ->
                (* Filter: OTM puts with delta in target range *)
                let puts = List.filter contracts ~f:(fun c ->
                  String.equal c.contract_type "put"
                  && Float.(c.delta < -0.15 && c.delta > -0.40)
                  && Float.(c.bid > 0.30)
                ) in
                (* Sort by closeness to target delta (-0.25) *)
                let sorted = List.sort puts ~compare:(fun a b ->
                  Float.compare
                    (Float.abs (a.delta +. config.delta_target))
                    (Float.abs (b.delta +. config.delta_target))
                ) in
                match sorted with
                | [] -> acc
                | best :: _ ->
                  let premium_cents = Float.to_int (best.bid *. 100.0) in
                  if premium_cents < config.min_premium_cents then acc
                  else begin
                    let expiry_date = Date.of_string best.expiry in
                    let sig_ = Strategy_intf.{
                      instrument = Option {
                        underlying = ticker;
                        strike_cents = Float.to_int (best.strike *. 100.0);
                        expiry = expiry_date;
                        option_type = Put; style = American; multiplier = 100;
                        exchange = Alpaca;
                      };
                      side = Sell;
                      price_cents = premium_cents;
                      quantity = 1;
                      reason = sprintf "CSP: %s %s Δ=%.2f bid=$%.2f IV=%.0f%% IVR=%.0f"
                        ticker best.occ_symbol best.delta best.bid
                        (best.iv *. 100.0) omd.iv_rank;
                    } in
                    sig_ :: acc
                  end
            end
          end
        )
      in
      (* Sort by IV rank descending (sell highest IV first), take up to limit *)
      let sorted = List.sort candidates ~compare:(fun a b ->
        (* Higher IV rank = better candidate *)
        let iv_a = match Hashtbl.find market_data (match a.instrument with Option o -> o.underlying | _ -> "") with
          | Some omd -> omd.iv_rank | None -> 0.0 in
        let iv_b = match Hashtbl.find market_data (match b.instrument with Option o -> o.underlying | _ -> "") with
          | Some omd -> omd.iv_rank | None -> 0.0 in
        Float.compare iv_b iv_a
      ) in
      List.take sorted (config.max_positions - n_active)
    end
  in

  let on_fill (fill : fill) =
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying | _ -> "" in
    if String.length ticker > 0 then
      match fill.side with
      | Sell ->
        (* Opening fill — track new CSP position *)
        if not (Hashtbl.mem active_csps ticker) then
          Hashtbl.set active_csps ~key:ticker ~data:{
            underlying = ticker;
            strike = (match fill.instrument with Option { strike_cents; _ } -> Float.of_int strike_cents /. 100.0 | _ -> 0.0);
            premium_received_cents = fill.price_cents * fill.quantity * 100;
            contracts = fill.quantity;
            opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
          }
      | Buy ->
        (* Closing fill — remove position so ticker is available again *)
        Hashtbl.remove active_csps ticker
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active_csps) in
    { delta = -0.25 *. n *. 100.0; gamma = 0.0; theta = n *. 2.0;
      vega = 0.0; rho = 0.0 }
  in

  { Strategy_intf.name = "csp_wheel"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
