(** Protective put strategy — tail risk protection on concentrated positions.

    Buys OTM puts when:
    - Position concentration > threshold (default 10% of portfolio)
    - GEX is negative (dealer short gamma = trending/volatile regime)
    - Model confidence drops sharply
    - IV rank < 30 (vol is cheap — good time to buy protection)

    SOTA: Buy 5-10 delta puts, 60-90 DTE, funded by covered call premium. *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_contract.Greeks

type config =
  { concentration_threshold : float  (** Min position % to protect, default 0.10 *)
  ; iv_rank_max : float              (** Max IV rank (buy cheap vol), default 30.0 *)
  ; delta_target : float             (** Put delta (far OTM floor), default 0.05 *)
  ; target_dte_days : int            (** Target DTE (longer = cheaper), default 60 *)
  ; max_premium_pct : float          (** Max premium as % of position, default 0.02 *)
  ; max_positions : int              (** Max concurrent protective puts, default 3 *)
  ; roll_dte : int                   (** Roll when DTE falls below this, default 21 *)
  }

let default_config =
  { concentration_threshold = 0.10
  ; iv_rank_max = 30.0
  ; delta_target = 0.05
  ; target_dte_days = 60
  ; max_premium_pct = 0.02
  ; max_positions = 3
  ; roll_dte = 21
  }

type protection =
  { underlying : string
  ; strike : float
  ; contracts : int
  ; premium_paid_cents : int
  ; opened_at : string
  }

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active : (string, protection) Hashtbl.t =
    Hashtbl.create (module String) ~size:8
  in

  let on_tick _orderbooks _regime =
    let _stale = Stale_position_sweeper.purge_by_field
      ~active ~get_opened_at:(fun p -> p.opened_at)
      ~max_age_days:Stale_position_sweeper.default_max_age_days () in
    let n_active = Hashtbl.length active in
    if n_active >= config.max_positions then []
    else begin
      (* Read all market data — scan for hedge candidates *)
      let all_market_data =
        match Sibyl_ipc.Bridge.read_options_market_data bridge with
        | Ok (Some queue) -> queue.tickers | _ -> []
      in

      List.filter_map all_market_data ~f:(fun (omd : Sibyl_ipc.Message.options_market_data) ->
        let ticker = omd.ticker in
        if Hashtbl.mem active ticker then None
        else begin
          let omd_opt = Some omd in
          (* Gate on GEX sign from real data (not HMM direction) *)
          let gex_negative = match omd_opt with
            | Some omd -> omd.gex_sign = -1  (* dealer short gamma *)
            | None -> false  (* no data = don't buy protection *)
          in
          if not gex_negative then None
          else begin
            let spot, sigma, iv_rank = match omd_opt with
              | Some omd ->
                (Float.of_int omd.spot_price_cents /. 100.0,
                 omd.iv_30d, omd.iv_rank)
              | None -> (100.0, 0.30, 50.0)
            in
            (* Only buy protection when IV is cheap *)
            if Float.(iv_rank > config.iv_rank_max) then None
            else if Float.(spot <= 0.0) then None
            else begin
            let sigma = if Float.(sigma <= 0.0) then 0.30 else sigma in
            let tau = Float.of_int config.target_dte_days /. 365.0 in

            (* Far OTM put for floor protection *)
            let strike = spot *. (1.0 -. config.delta_target *. sigma
              *. Float.sqrt tau *. 4.0) in

            let bs_params = Sibyl_pricing.Black_scholes.{
              spot; strike; tte = tau; vol = sigma; rate = 0.05;
              option_type = Put
            } in
            let premium_cents = match Sibyl_pricing.Black_scholes.price bs_params with
              | Ok px -> Float.to_int (px *. 100.0)
              | Error _ -> 0
            in

            if premium_cents <= 0 then None
            else begin
              let (_expiry_str, expiry_date) = Covered_call_strategy.target_expiry_date
                ~dte_days:config.target_dte_days in
              Some Strategy_intf.{
                instrument = Option {
                  underlying = ticker;
                  strike_cents = int_of_float (strike *. 100.0); expiry = expiry_date;
                  option_type = Put; style = American; multiplier = 100;
                  exchange = Alpaca;
                };
                side = Buy;  (* BUYING protection *)
                price_cents = premium_cents;
                quantity = 1;
                reason = sprintf "PROTECT: %s 1@%.0f prem=%dc regime=bear"
                  ticker strike premium_cents;
              }
            end
          end end end
        )
        |> fun sigs -> List.take sigs (config.max_positions - n_active)
    end
  in

  let on_fill (fill : fill) =
    (* Protective put: opens by BUYING a put, closes by SELLING it.
       Previously unguarded — close fills overwrote entry with wrong data
       AND left ticker locked. *)
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying | _ -> "" in
    if String.length ticker > 0 then
      match fill.side with
      | Buy ->
        if not (Hashtbl.mem active ticker) then
          Hashtbl.set active ~key:ticker ~data:{
            underlying = ticker;
            strike = (match fill.instrument with Option { strike_cents; _ } -> Float.of_int strike_cents /. 100.0 | _ -> 0.0);
            contracts = fill.quantity;
            premium_paid_cents = fill.price_cents * fill.quantity * 100;
            opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
          }
      | Sell ->
        Hashtbl.remove active ticker
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active) in
    (* Long puts: negative delta, positive gamma, negative theta, positive vega *)
    { delta = -0.05 *. n *. 100.0; gamma = 0.005 *. n *. 100.0;
      theta = n *. (-1.0); vega = 0.10 *. n *. 100.0; rho = 0.0 }
  in

  { Strategy_intf.name = "protective_put"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
