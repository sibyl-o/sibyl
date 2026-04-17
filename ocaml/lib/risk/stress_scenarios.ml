(** Portfolio stress testing — scenario P&L for risk management.

    Computes what happens to the portfolio under adverse conditions:
    - Vol spike: IV +20%, +50%
    - Vol crush: IV -20%
    - Crash: spot -5%, -10%
    - Rally: spot +5%
    - Rate shock: +100bps

    Each scenario reprices all positions using BS with shocked params
    and computes the portfolio P&L delta.

    Reference: CBOE margin methodology, SPAN-like scenario analysis. *)

open! Core

(** A single scenario definition. *)
type scenario =
  { name : string
  ; spot_shock_pct : float   (** e.g. -0.05 = spot drops 5% *)
  ; vol_shock_pct : float    (** e.g. +0.20 = vol increases by 20% relative *)
  ; rate_shock_bps : float   (** e.g. +100 = rate increases 1% *)
  ; tte_shift_days : float   (** e.g. -1.0 = one day passes *)
  }

(** Result of running one scenario on one position. *)
type position_scenario =
  { instrument : string
  ; current_value_cents : int
  ; scenario_value_cents : int
  ; pnl_cents : int
  }

(** Result of running one scenario on the full portfolio. *)
type scenario_result =
  { scenario : scenario
  ; total_pnl_cents : int
  ; worst_position : string
  ; worst_pnl_cents : int
  ; positions : position_scenario list
  }

(** Standard scenarios for a derivatives desk. *)
let standard_scenarios =
  [ { name = "Vol +20%"; spot_shock_pct = 0.0; vol_shock_pct = 0.20;
      rate_shock_bps = 0.0; tte_shift_days = 0.0 }
  ; { name = "Vol +50%"; spot_shock_pct = 0.0; vol_shock_pct = 0.50;
      rate_shock_bps = 0.0; tte_shift_days = 0.0 }
  ; { name = "Vol -20%"; spot_shock_pct = 0.0; vol_shock_pct = -0.20;
      rate_shock_bps = 0.0; tte_shift_days = 0.0 }
  ; { name = "Crash -5%"; spot_shock_pct = -0.05; vol_shock_pct = 0.30;
      rate_shock_bps = 0.0; tte_shift_days = 0.0 }
  ; { name = "Crash -10%"; spot_shock_pct = -0.10; vol_shock_pct = 0.50;
      rate_shock_bps = 0.0; tte_shift_days = 0.0 }
  ; { name = "Rally +5%"; spot_shock_pct = 0.05; vol_shock_pct = -0.10;
      rate_shock_bps = 0.0; tte_shift_days = 0.0 }
  ; { name = "Rally +10%"; spot_shock_pct = 0.10; vol_shock_pct = -0.20;
      rate_shock_bps = 0.0; tte_shift_days = 0.0 }
  ; { name = "Rate +100bp"; spot_shock_pct = 0.0; vol_shock_pct = 0.0;
      rate_shock_bps = 100.0; tte_shift_days = 0.0 }
  ; { name = "Rate -100bp"; spot_shock_pct = 0.0; vol_shock_pct = 0.0;
      rate_shock_bps = -100.0; tte_shift_days = 0.0 }
  ; { name = "1-Day Theta"; spot_shock_pct = 0.0; vol_shock_pct = 0.0;
      rate_shock_bps = 0.0; tte_shift_days = -1.0 }
  ]

(** Price a single option position under a scenario.
    Returns (current_value_cents, scenario_value_cents). *)
let price_under_scenario
    ~(spot : float) ~(strike : float) ~(tte : float)
    ~(vol : float) ~(rate : float)
    ~(option_type : Sibyl_contract.Instrument.option_type)
    ~(quantity : int) ~(side : Sibyl_contract.Instrument.side)
    ~(scenario : scenario)
  : int * int =
  let open Sibyl_pricing.Black_scholes in
  let current_params = { spot; strike; tte; vol; rate; option_type } in
  let current_price = match price current_params with
    | Ok p -> p *. 100.0 *. Float.of_int quantity
    | Error _ -> 0.0 in

  let shocked_spot = spot *. (1.0 +. scenario.spot_shock_pct) in
  let shocked_vol = vol *. (1.0 +. scenario.vol_shock_pct) in
  let shocked_rate = rate +. (scenario.rate_shock_bps /. 10000.0) in
  let shocked_tte = Float.max 0.001 (tte -. scenario.tte_shift_days /. 365.0) in

  let shocked_params = { spot = shocked_spot; strike; tte = shocked_tte;
                         vol = Float.max 0.01 shocked_vol; rate = shocked_rate;
                         option_type } in
  let scenario_price = match price shocked_params with
    | Ok p -> p *. 100.0 *. Float.of_int quantity
    | Error _ -> 0.0 in

  (* For sells, P&L is inverted *)
  let sign = match side with Sibyl_contract.Instrument.Buy -> 1.0 | Sell -> -1.0 in
  let curr_cents = Float.to_int (current_price *. sign) in
  let scen_cents = Float.to_int (scenario_price *. sign) in
  (curr_cents, scen_cents)

(** IPC type for stress results. *)
type stress_results_ipc =
  { scenarios : scenario_summary list
  ; worst_scenario : string
  ; worst_pnl_cents : int
  ; updated_at : string
  }

and scenario_summary =
  { name : string
  ; total_pnl_cents : int
  ; n_positions : int
  }
