(** Greeks P&L attribution — daily decomposition of portfolio P&L.

    For each day, decomposes total P&L into:
    - Delta P&L: from spot price moves (delta × dS)
    - Gamma P&L: from convexity of delta (0.5 × gamma × dS²)
    - Theta P&L: from time decay (theta × dt)
    - Vega P&L: from vol changes (vega × dVol)
    - Residual: unexplained (higher-order effects, discrete hedging, etc.)

    This tells the desk: "We made $X today. $Y was from theta income,
    $Z was from delta, $W was from vol changes."

    Reference: Hull (2018) ch.19, "Options Greeks and Trading Strategies"
    Standard institutional P&L attribution methodology. *)

open! Core

(** A single day's P&L attribution. *)
type daily_attribution =
  { date : string
  ; total_pnl_cents : int
  ; delta_pnl_cents : int      (** From spot moves: Σ(delta_i × dS_i × qty_i × 100) *)
  ; gamma_pnl_cents : int      (** From convexity: Σ(0.5 × gamma_i × dS_i² × qty_i × 100) *)
  ; theta_pnl_cents : int      (** From time decay: Σ(theta_i × qty_i × 100) *)
  ; vega_pnl_cents : int       (** From vol changes: Σ(vega_i × dVol_i × qty_i × 100) *)
  ; residual_cents : int       (** Unexplained: total - (delta + gamma + theta + vega) *)
  }

(** Compute daily P&L attribution for the portfolio.

    Inputs:
    - positions: list of (greeks, spot_change, vol_change, quantity, is_short)
    - total_pnl_cents: actual portfolio P&L for the day

    The Greeks-based estimate may not exactly match the actual P&L due to
    discrete hedging, bid-ask, and higher-order effects. The residual
    captures this gap.

    [multiplier] is the contracts→underlying-units factor (default 100 for
    listed equity options; pass 1.0 for Deribit crypto options, where one
    contract is one coin). *)
let compute_daily
    ?(multiplier = 100.0)
    ~(positions : (Sibyl_contract.Greeks.t * float * float * int * bool) list)
    ~(total_pnl_cents : int)
    ~(date : string)
    ()
  : daily_attribution =
  let delta_pnl = ref 0.0 in
  let gamma_pnl = ref 0.0 in
  let theta_pnl = ref 0.0 in
  let vega_pnl = ref 0.0 in

  List.iter positions ~f:(fun (greeks, spot_change, vol_change, qty, is_short) ->
    let sign = if is_short then -1.0 else 1.0 in
    let q = Float.of_int qty *. sign *. multiplier in

    (* Delta P&L = delta × dS × qty × multiplier *)
    delta_pnl := !delta_pnl +. (greeks.delta *. spot_change *. q);

    (* Gamma P&L = 0.5 × gamma × dS² × qty × multiplier *)
    gamma_pnl := !gamma_pnl +. (0.5 *. greeks.gamma *. spot_change *. spot_change *. q);

    (* Theta P&L = theta × qty × multiplier (theta is already per day) *)
    theta_pnl := !theta_pnl +. (greeks.theta *. q);

    (* Vega P&L = vega × dVol × qty × multiplier *)
    vega_pnl := !vega_pnl +. (greeks.vega *. vol_change *. q);
  );

  (* Round to nearest cent (cents-not-floats rule); Float.to_int alone
     truncates toward zero and would bias each component low. *)
  let to_cents x = Float.to_int (Float.round_nearest x) in
  let d = to_cents !delta_pnl in
  let g = to_cents !gamma_pnl in
  let t = to_cents !theta_pnl in
  let v = to_cents !vega_pnl in
  let residual = total_pnl_cents - d - g - t - v in

  { date; total_pnl_cents;
    delta_pnl_cents = d; gamma_pnl_cents = g;
    theta_pnl_cents = t; vega_pnl_cents = v;
    residual_cents = residual }

(** Running cumulative attribution across days, for the IPC export. Mutable so
    the trader can [accumulate] each daily boundary and then publish via
    {!to_message_ipc} → [Sibyl_ipc.Bridge.write_pnl_attribution]. *)
type accumulator =
  { mutable cum_delta_cents : int
  ; mutable cum_gamma_cents : int
  ; mutable cum_theta_cents : int
  ; mutable cum_vega_cents : int
  ; mutable n_days : int
  }

let create_accumulator () =
  { cum_delta_cents = 0; cum_gamma_cents = 0; cum_theta_cents = 0; cum_vega_cents = 0; n_days = 0 }

(** Fold one day's attribution into the running totals. *)
let accumulate (acc : accumulator) (a : daily_attribution) : unit =
  acc.cum_delta_cents <- acc.cum_delta_cents + a.delta_pnl_cents;
  acc.cum_gamma_cents <- acc.cum_gamma_cents + a.gamma_pnl_cents;
  acc.cum_theta_cents <- acc.cum_theta_cents + a.theta_pnl_cents;
  acc.cum_vega_cents <- acc.cum_vega_cents + a.vega_pnl_cents;
  acc.n_days <- acc.n_days + 1

(** Build the IPC record Python reads as a feature (see
    [Sibyl_ipc.Message.pnl_attribution_ipc]). [acc] should already reflect
    [today] (i.e. call {!accumulate} first). *)
let to_message_ipc
      (acc : accumulator)
      (today : daily_attribution)
      ~(updated_at : string)
  : Sibyl_ipc.Message.pnl_attribution_ipc
  =
  { date = today.date
  ; total_pnl_cents = today.total_pnl_cents
  ; delta_pnl_cents = today.delta_pnl_cents
  ; gamma_pnl_cents = today.gamma_pnl_cents
  ; theta_pnl_cents = today.theta_pnl_cents
  ; vega_pnl_cents = today.vega_pnl_cents
  ; residual_cents = today.residual_cents
  ; cumulative_delta_cents = acc.cum_delta_cents
  ; cumulative_gamma_cents = acc.cum_gamma_cents
  ; cumulative_theta_cents = acc.cum_theta_cents
  ; cumulative_vega_cents = acc.cum_vega_cents
  ; n_days = acc.n_days
  ; updated_at
  }

(** Summary string for logging. *)
let to_string (a : daily_attribution) =
  sprintf "P&L %+dc = Δ%+dc + Γ%+dc + Θ%+dc + ν%+dc + res%+dc"
    a.total_pnl_cents
    a.delta_pnl_cents a.gamma_pnl_cents
    a.theta_pnl_cents a.vega_pnl_cents
    a.residual_cents
