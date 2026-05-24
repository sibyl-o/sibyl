(** ES futures options vol surface (FU2 PR-2).

    Mirrors [Live_surface] (Alpaca equities chain) but reads from
    [/tmp/sibyl-dx/es_options_chain.json] which the Python-side
    [scripts/es_options_chain_fetcher.py] writes from IBKR via [ib_async].

    Public surface (intentionally a strict subset of [Live_surface]):

    - {!read_chain} — IPC reader, hides the bridge plumbing
    - {!calibrate} — SVI fit for the front-month ES contract
    - {!atm_vol_at_term} / {!skew_at_term} — term-structure queries that
      [PortfolioOrchestrator] (PR-4) and [festina_writer] (PR-3 Bates
      integration) consume

    The chain shape is byte-identical to [options_chain_queue]; the only
    schema friction is IBKR's [YYYYMMDD] expiry vs ISO [YYYY-MM-DD], so
    we normalize before handing off to the [Live_surface] helpers. *)

open! Core

type underlying_surface = Live_surface.underlying_surface
type contract_zscore = Live_surface.contract_zscore

(** Normalize IBKR's [YYYYMMDD] expiry to ISO [YYYY-MM-DD] so
    [Core.Date.of_string] parses cleanly. Pass-through if the input is
    already ISO or doesn't match the [YYYYMMDD] shape. *)
let normalize_expiry (expiry : string) : string =
  if String.length expiry = 8
     && String.for_all expiry ~f:Char.is_digit
  then
    let y = String.sub expiry ~pos:0 ~len:4 in
    let m = String.sub expiry ~pos:4 ~len:2 in
    let d = String.sub expiry ~pos:6 ~len:2 in
    y ^ "-" ^ m ^ "-" ^ d
  else expiry

(** Rewrite a contract's expiry to ISO form. The chain message type is a
    record (no map-over-field combinator), so we destructure-rebuild. *)
let normalize_contract (c : Sibyl_ipc.Message.options_chain_contract)
  : Sibyl_ipc.Message.options_chain_contract
  =
  { c with expiry = normalize_expiry c.expiry }

(** Read the ES options chain artifact. Returns [None] if the file is
    missing (writer hasn't run yet) or malformed; surfaces a parse error
    via [Error] so the caller can log the cause. *)
let read_chain (bridge : Sibyl_ipc.Bridge.t)
  : (Sibyl_ipc.Message.options_chain_queue option, string) Result.t
  =
  Sibyl_ipc.Bridge.read_es_options_chain bridge

(** Calibrate the front-month ES surface. Returns [None] when the chain
    is missing, empty, or has too few IV points for a stable SVI fit
    (see [Vol_surface.fit]'s 6-point minimum). *)
let calibrate
    ~(bridge : Sibyl_ipc.Bridge.t)
  : underlying_surface option
  =
  match read_chain bridge with
  | Error _ -> None
  | Ok None -> None
  | Ok (Some chain) ->
    (* The fetcher emits exactly one ticker (front-month ES); we still
       loop defensively so multi-expiry roll-forward in PR-3 doesn't
       require a code change here. *)
    let candidates =
      List.filter_map chain.tickers ~f:(fun ticker ->
        let normalized_contracts =
          List.map ticker.contracts ~f:normalize_contract
        in
        (* Pull spot from the first contract's underlying field is a no-op
           — the chain schema doesn't carry spot at the ticker level. We
           use the strike-weighted ATM-anchor strategy: median strike of
           the ATM band serves as a proxy until PR-4 wires a real spot
           feed from spot_prices.json. *)
        let strikes =
          List.map normalized_contracts ~f:(fun c -> c.strike)
          |> List.sort ~compare:Float.compare
        in
        let spot =
          match strikes with
          | [] -> 0.0
          | _ ->
            let n = List.length strikes in
            List.nth_exn strikes (n / 2)
        in
        if Float.(spot <= 0.0)
        then None
        else
          let surface =
            Live_surface.calibrate_underlying
              ~underlying:ticker.underlying
              ~spot
              ~contracts:normalized_contracts
          in
          if Option.is_some surface.svi_params then Some surface else None)
    in
    List.hd candidates

(** ATM implied volatility at [term_days] horizon.

    Returns [None] when the surface failed to fit or [term_days] is
    non-positive. The SVI total-variance at [k=0] divided by [tte] gives
    the squared ATM IV; we return the square root. *)
let atm_vol_at_term (surface : underlying_surface) ~(term_days : int)
  : float option
  =
  if term_days <= 0
  then None
  else
    match surface.svi_params with
    | None -> None
    | Some params ->
      let tte = Float.of_int term_days /. 365.0 in
      Sibyl_pricing.Vol_surface.interpolate_vol
        params
        ~log_moneyness:0.0
        ~tte

(** Skew at [term_days]: 10-delta-equivalent put IV minus 10-delta call
    IV, signed so positive = downside-skewed (the common ES regime).

    Uses fixed log-moneyness offsets of ±0.1 as a Phase-2 proxy for true
    10-delta strikes (which would require a BS root-find at each call).
    The proxy is monotonic in skew, which is what PortfolioOrchestrator
    needs for [futures_share] gating; precise 10-delta strikes can land
    in PR-3 alongside the Bates calibration. *)
let skew_at_term (surface : underlying_surface) ~(term_days : int)
  : float option
  =
  if term_days <= 0
  then None
  else
    match surface.svi_params with
    | None -> None
    | Some params ->
      let tte = Float.of_int term_days /. 365.0 in
      let put_iv =
        Sibyl_pricing.Vol_surface.interpolate_vol
          params
          ~log_moneyness:(-0.1)
          ~tte
      in
      let call_iv =
        Sibyl_pricing.Vol_surface.interpolate_vol
          params
          ~log_moneyness:0.1
          ~tte
      in
      (match put_iv, call_iv with
       | Some p, Some c -> Some (p -. c)
       | _ -> None)
