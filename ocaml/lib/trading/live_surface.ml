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
  ; zscore : float        (** (market_iv - fitted_iv) / fit_std; >0 = rich, <0 = cheap *)
  ; bid : float
  ; ask : float
  ; delta : float
  }

(** Calibrate SVI surface from live chain data for a single underlying. *)
let calibrate_underlying
    ~(underlying : string)
    ~(spot : float)
    ~(contracts : Sibyl_ipc.Message.options_chain_contract list)
  : underlying_surface =
  (* Convert chain contracts to vol_points *)
  let vol_points =
    List.filter_map contracts ~f:(fun c ->
      if Float.(c.iv <= 0.0 || c.iv > 3.0) then None  (* filter bad IV *)
      else if Float.(c.bid <= 0.0) then None             (* illiquid *)
      else if Float.(spot <= 0.0) then None
      else
        let log_m = Float.log (c.strike /. spot) in
        (* Approximate TTE from expiry string *)
        let tte = match (try Some (Date.of_string c.expiry) with _ -> None) with
          | Some d ->
            let today = Date.today ~zone:Time_float.Zone.utc in
            let days = Date.diff d today in
            Float.of_int (Int.max 1 days) /. 365.0
          | None -> 30.0 /. 365.0  (* fallback 30 days *)
        in
        Some Sibyl_pricing.Vol_surface.{ strike = c.strike; tte_years = tte;
                           iv = c.iv; log_moneyness = log_m }
    )
  in
  match Sibyl_pricing.Vol_surface.fit_with_diagnostics vol_points ~spot with
  | None ->
    { underlying; spot; svi_params = None; n_points = List.length vol_points;
      fit_mse = Float.infinity; contracts = [] }
  | Some (params, diag) ->
    (* Compute z-scores: how far each contract's IV is from the fitted surface *)
    let std = Float.sqrt diag.mse in
    let scored =
      List.filter_map contracts ~f:(fun c ->
        if Float.(c.iv <= 0.0 || c.bid <= 0.0 || spot <= 0.0) then None
        else
          let log_m = Float.log (c.strike /. spot) in
          let tte = match (try Some (Date.of_string c.expiry) with _ -> None) with
            | Some d ->
              let days = Date.diff d (Date.today ~zone:Time_float.Zone.utc) in
              Float.of_int (Int.max 1 days) /. 365.0
            | None -> 30.0 /. 365.0
          in
          match Sibyl_pricing.Vol_surface.interpolate_vol params ~log_moneyness:log_m ~tte with
          | None -> None
          | Some fitted_iv ->
            let z = if Float.(std > 1e-8)
              then (c.iv -. fitted_iv) /. std
              else 0.0 in
            Some { occ_symbol = c.occ_symbol; strike = c.strike;
                   expiry = c.expiry; contract_type = c.contract_type;
                   market_iv = c.iv; fitted_iv; zscore = z;
                   bid = c.bid; ask = c.ask; delta = c.delta }
      )
    in
    { underlying; spot; svi_params = Some params;
      n_points = List.length vol_points; fit_mse = diag.mse;
      contracts = scored }

(** Calibrate surfaces for all underlyings in the options chain. *)
let calibrate_all
    ~(bridge : Sibyl_ipc.Bridge.t)
    ~(spot_prices : (string, float) Hashtbl.t)
  : underlying_surface list =
  match Sibyl_ipc.Bridge.read_options_chain bridge with
  | Ok (Some chain) ->
    List.filter_map chain.tickers ~f:(fun ticker_data ->
      let underlying = ticker_data.underlying in
      let spot = Hashtbl.find spot_prices underlying
        |> Option.value ~default:0.0 in
      if Float.(spot <= 0.0) then None
      else
        let surface = calibrate_underlying ~underlying ~spot
          ~contracts:ticker_data.contracts in
        if Option.is_some surface.svi_params then Some surface
        else None
    )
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
