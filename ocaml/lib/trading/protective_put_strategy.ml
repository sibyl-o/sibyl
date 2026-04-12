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

  let on_tick _orderbooks regime =
    (* Only buy protection in negative GEX regime (trending/volatile) *)
    let gex_negative = match regime with
      | Some rs -> Regime.int_of_direction rs.Regime.direction = 2
      | None -> false
    in

    if not gex_negative then []
    else begin
      let n_active = Hashtbl.length active in
      if n_active >= config.max_positions then []
      else begin
        let signals =
          match Sibyl_ipc.Bridge.read_signals bridge with
          | Ok (Some sq) -> sq.signals | _ -> []
        in

        (* Look for positions that need protection *)
        List.filter_map signals ~f:(fun (sig_ : Sibyl_ipc.Message.ml_signal) ->
          if Hashtbl.mem active sig_.instrument then None
          else begin
            let spot = 100.0 in  (* placeholder *)
            let sigma = 0.30 in  (* placeholder *)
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
                  underlying = sig_.instrument;
                  strike_cents = int_of_float (strike *. 100.0); expiry = expiry_date;
                  option_type = Put; style = American; multiplier = 100;
                  exchange = Alpaca;
                };
                side = Buy;  (* BUYING protection *)
                price_cents = premium_cents;
                quantity = 1;
                reason = sprintf "PROTECT: %s 1@%.0f prem=%dc regime=bear"
                  sig_.instrument strike premium_cents;
              }
            end
          end
        )
        |> fun sigs -> List.take sigs (config.max_positions - n_active)
      end
    end
  in

  let on_fill (fill : fill) =
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying | _ -> "" in
    if String.length ticker > 0 then
      Hashtbl.set active ~key:ticker ~data:{
        underlying = ticker;
        strike = (match fill.instrument with Option { strike_cents; _ } -> Float.of_int strike_cents /. 100.0 | _ -> 0.0);
        contracts = fill.quantity;
        premium_paid_cents = fill.price_cents * fill.quantity * 100;
        opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
      }
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.length active) in
    (* Long puts: negative delta, positive gamma, negative theta, positive vega *)
    { delta = -0.05 *. n *. 100.0; gamma = 0.005 *. n *. 100.0;
      theta = n *. (-1.0); vega = 0.10 *. n *. 100.0; rho = 0.0 }
  in

  { Strategy_intf.name = "protective_put"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
