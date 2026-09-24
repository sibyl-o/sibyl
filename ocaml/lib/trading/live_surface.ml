(** Live volatility surface calibration from options chain data.

    Reads options_chain.json (from Python → Alpaca), fits SVI surface
    per underlying, computes z-scores to identify rich/cheap options,
    and writes results to IPC for strategies and dashboard.

    Usage:
      let surface = Live_surface.calibrate bridge ~spot_prices
      Live_surface.write_to_ipc bridge surface *)

open! Core

(** Per-underlying calibration result. *)
type underlying_surface =
  { underlying : string
  ; spot : float
  ; svi_params : Sibyl_pricing.Vol_surface.params option
  ; n_points : int
  ; fit_mse : float
  ; contracts : contract_zscore list
  }

and contract_zscore =
  { occ_symbol : string
  ; strike : float
  ; expiry : string
  ; contract_type : string
  ; market_iv : float
  ; fitted_iv : float
  ; zscore : float        (** total-variance residual / fit RMSE; >0 = rich, <0 = cheap *)
  ; bid : float
  ; ask : float
  ; delta : float
  }

(** Default risk-free rate used when inverting IV from mid-price. The
    SVI fit is insensitive to small rate errors (~5bp in IV per 1pt of
    rate at 30d), so a static 5% constant is fine for now. Promote to
    a config / FRED-fetched DGS3MO value later if needed. *)
let default_rate = 0.05

(** Compute time-to-expiry in years from an ISO date string. Returns
    [None] when the date can't be parsed or is in the past. *)
let tte_years_of_expiry (expiry : string) : float option =
  match (try Some (Date.of_string expiry) with _ -> None) with
  | Some d ->
    let today = Date.today ~zone:Time_float.Zone.utc in
    let days = Date.diff d today in
    if days <= 0 then None
    else Some (Float.of_int days /. 365.0)
  | None -> None

(** Best-effort IV per chain contract.

    Prefers the contract's published [c.iv] when it looks sane (0 < iv ≤ 3).
    Otherwise inverts IV from the mid bid-ask using Black-Scholes
    Newton-Raphson — this is the path that lets the free Alpaca options
    chain (Greeks tier-gated, $99/mo for OPRA) drive the SVI surface
    on a paper-trading deployment.

    Returns [None] when:
    - The contract is illiquid (no bid, or mid is zero)
    - Spot or TTE is non-positive
    - BS inversion failed to converge (very deep OTM, no vega)
    - Inverted IV lies outside the (0, 3] sanity band

    Cost: the inversion is ~50-100 iterations of BS pricing per
    contract; for a 1000-strike SPY chain that's ~3-5ms total.

    [effective_iv_at] takes the tenor as an argument so a caller that has
    already read the clock inverts at THAT tenor; [effective_iv] reads it once
    and delegates. Before 2026-09-24 this function read [tte_years_of_expiry]
    twice itself (once to refuse an expired contract, once for the inversion),
    and [usable_contracts] read it a third time, so a call straddling UTC
    midnight could invert at one tenor and fit at another. *)
let effective_iv_at
    ~(spot : float)
    ~(rate : float)
    ~(tte : float)
    (c : Sibyl_ipc.Message.options_chain_contract)
  : float option
  =
  if not (Float.is_finite spot) || Float.(spot <= 0.0)
     || not (Float.is_finite tte) || Float.(tte <= 0.0)
  then None
  else if Float.(c.iv > 0.0 && c.iv <= 3.0)
  then Some c.iv
  else if Float.(c.bid <= 0.0 || c.ask <= 0.0)
  then None
  else (
    let mid = (c.bid +. c.ask) /. 2.0 in
    if Float.(mid <= 0.0)
    then None
    else (
      let option_type =
        match String.lowercase c.contract_type with
        | "call" -> Sibyl_contract.Instrument.Call
        | "put" -> Sibyl_contract.Instrument.Put
        | _ -> Sibyl_contract.Instrument.Call  (* defensive default *)
      in
      match
        Sibyl_pricing.Black_scholes.implied_vol
          ~spot
          ~strike:c.strike
          ~tte
          ~rate
          ~option_type
          ~market_price:mid
          ()
      with
      | Some iv when Float.(iv > 0.0 && iv <= 3.0) -> Some iv
      | _ -> None))

let effective_iv
    ~(spot : float)
    ~(rate : float)
    (c : Sibyl_ipc.Message.options_chain_contract)
  : float option
  =
  match tte_years_of_expiry c.expiry with
  | None -> None
  | Some tte -> effective_iv_at ~spot ~rate ~tte c

(** The contracts a surface is fitted to and scored against: quoted (bid > 0),
    with an effective IV (published when sane, BS-inverted from mid
    otherwise) and a tenor, each read ONCE.

    The tenor is carried rather than re-read because [tte_years_of_expiry]
    reads the clock. [calibrate_underlying] used to call it again when
    building vol points and again when scoring, and substitute a 30-day tenor
    when it returned [None] — "unreachable, because [effective_iv] already
    refuses an unparseable expiry". It was reachable: a calibration straddling
    UTC midnight re-reads a contract on its expiry day as expired, and that
    contract was then fitted and scored at an invented 30 days. One read — the
    inversion takes the same tenor via [effective_iv_at] — and no fallback.
    Shared with [tools/svi_gate_replay.ml], so the replay cannot drift from the
    construction it replays. Stated, not tested: nothing in the suite can make
    the clock move mid-call, so re-introducing a second read would survive it;
    the structure (the tenor is a value, not a call) is the guard. *)
let usable_contracts
    ~(spot : float)
    ~(rate : float)
    (contracts : Sibyl_ipc.Message.options_chain_contract list)
  : (Sibyl_ipc.Message.options_chain_contract * float * float) list
  =
  List.filter_map contracts ~f:(fun c ->
    if Float.(c.bid <= 0.0)
    then None
    else (
      match tte_years_of_expiry c.expiry with
      | None -> None
      | Some tte -> Option.map (effective_iv_at ~spot ~rate ~tte c) ~f:(fun iv -> c, iv, tte)))

let vol_point_of ~(spot : float) (c, iv, tte) : Sibyl_pricing.Vol_surface.vol_point =
  { strike = c.Sibyl_ipc.Message.strike
  ; tte_years = tte
  ; iv
  ; log_moneyness = Float.log (c.strike /. spot)
  }

(** Calibrate SVI surface from live chain data for a single underlying. *)
let calibrate_underlying
    ~(underlying : string)
    ~(spot : float)
    ~(contracts : Sibyl_ipc.Message.options_chain_contract list)
  : underlying_surface =
  let usable = usable_contracts ~spot ~rate:default_rate contracts in
  let vol_points = List.map usable ~f:(vol_point_of ~spot) in
  match Sibyl_pricing.Vol_surface.fit_with_diagnostics vol_points ~spot with
  | None ->
    { underlying
    ; spot
    ; svi_params = None
    ; n_points = List.length vol_points
    ; fit_mse = Float.infinity
    ; contracts = []
    }
  | Some (params, diag) ->
    (* Compute normalized total-variance residuals against the fitted surface.
       Use the same [effective_iv] path so the z-score uses the BS-inverted
       value when the chain didn't have a published IV. *)
    let std = Float.sqrt diag.mse in
    let scored =
      List.filter_map usable ~f:(fun (c, iv, tte) ->
          let log_m = Float.log (c.strike /. spot) in
          (* A contract whose fitted w < 0 at its strike is DROPPED ([None]):
             the surface has no volatility there. Before 2026-09-15 it was
             scored against fitted_iv = 0, a large spurious "rich" z. *)
          match
            Sibyl_pricing.Vol_surface.interpolate_vol params ~log_moneyness:log_m ~tte
          with
          | None -> None
          | Some fitted_iv ->
            (* 1e-8 is a zero-denominator guard, not a calibrated bound.
               Moving it OUT (1e300) is caught by the mispricing-score tests;
               moving it IN (1e-9) survives, because no chain can be made to
               fit to an RMSE inside (1e-9, 1e-8] on demand through
               Nelder-Mead. Named so the survivor is a decision, not a gap. *)
            let z =
              if Float.(std > 1e-8)
              then ((iv *. iv -. fitted_iv *. fitted_iv) *. tte) /. std
              else 0.0
            in
            Some
              { occ_symbol = c.occ_symbol
              ; strike = c.strike
              ; expiry = c.expiry
              ; contract_type = c.contract_type
              ; market_iv = iv
              ; fitted_iv
              ; zscore = z
              ; bid = c.bid
              ; ask = c.ask
              ; delta = c.delta
              })
    in
    { underlying
    ; spot
    ; svi_params = Some params
    ; n_points = List.length vol_points
    ; fit_mse = diag.mse
    ; contracts = scored
    }

(** Calibrate surfaces for all underlyings in the options chain. *)
let calibrate_all
    ~(bridge : Sibyl_ipc.Bridge.t)
    ~(spot_prices : (string, float) Hashtbl.t)
  : underlying_surface list =
  match Sibyl_ipc.Bridge.read_options_chain bridge with
  | Ok (Some chain) ->
    (* Per-underlying calibration is pure, CPU-bound and independent → a natural
       parallel map (roadmap D3). Default num_domains=1 = sequential = identical
       to the old List.filter_map; SIBYL_DX_CALIB_DOMAINS opts in. Runs in the
       synchronous `festina-write` batch path only — NOT the Async trader loop
       (domainslib + Async do not compose). spot_prices is read-only here, so
       concurrent Hashtbl reads are safe. *)
    Parallel.map chain.tickers ~f:(fun (ticker_data : Sibyl_ipc.Message.options_chain_ticker) ->
      let underlying = ticker_data.underlying in
      let spot = Hashtbl.find spot_prices underlying |> Option.value ~default:0.0 in
      if Float.(spot <= 0.0)
      then None
      else (
        let surface =
          calibrate_underlying ~underlying ~spot ~contracts:ticker_data.contracts
        in
        if Option.is_some surface.svi_params then Some surface else None))
    |> List.filter_opt
  | _ -> []

(** Find the richest options to sell (highest z-score) and cheapest to buy (lowest). *)
let find_mispricings (surfaces : underlying_surface list) ~(min_zscore : float) =
  let all_scored =
    List.concat_map surfaces ~f:(fun s ->
      List.map s.contracts ~f:(fun c -> (s.underlying, c))
    )
  in
  let rich = List.filter all_scored ~f:(fun (_, c) -> Float.(c.zscore > min_zscore))
    |> List.sort ~compare:(fun (_, a) (_, b) -> Float.compare b.zscore a.zscore) in
  let cheap = List.filter all_scored ~f:(fun (_, c) -> Float.(c.zscore < Float.neg min_zscore))
    |> List.sort ~compare:(fun (_, a) (_, b) -> Float.compare a.zscore b.zscore) in
  (rich, cheap)
