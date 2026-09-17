(** Configuration loader with flat TOML parsing.

    Supports [section] headers, key = value pairs (string, int, float, bool),
    comments (#), and environment variable overrides.

    Phase 3: real TOML parsing (flat sections, no nested tables). *)

open! Core

(** Parse a TOML file into (section, key, value) triples.
    Supports: [section], key = "string", key = 123, key = 1.5, key = true/false.
    Lines starting with # are comments. Empty lines are skipped. *)
let parse_toml (content : string) : (string * string * string) list =
  let section = ref "" in
  let entries = ref [] in
  String.split_lines content
  |> List.iter ~f:(fun line ->
    let trimmed = String.strip line in
    if String.is_empty trimmed || String.is_prefix trimmed ~prefix:"#"
    then ()  (* skip comments and blank lines *)
    else if String.is_prefix trimmed ~prefix:"["
            && String.is_suffix trimmed ~suffix:"]"
    then
      (* Section header *)
      section := String.sub trimmed ~pos:1 ~len:(String.length trimmed - 2)
    else
      (* key = value *)
      match String.lsplit2 trimmed ~on:'=' with
      | Some (key, value) ->
        let key = String.strip key in
        let value = String.strip value in
        (* Strip quotes from string values *)
        let value =
          if String.length value >= 2
             && Char.equal (String.get value 0) '"'
             && Char.equal (String.get value (String.length value - 1)) '"'
          then String.sub value ~pos:1 ~len:(String.length value - 2)
          else value
        in
        entries := (!section, key, value) :: !entries
      | None -> ());
  List.rev !entries

(** Look up a value in parsed TOML entries. *)
let find_entry entries ~section ~key =
  List.find_map entries ~f:(fun (s, k, v) ->
    if String.equal s section && String.equal k key
    then Some v
    else None)

(** Parse a TOML string list: ["a", "b", "c"] *)
let parse_string_list (s : string) : string list =
  if String.is_prefix s ~prefix:"[" && String.is_suffix s ~suffix:"]"
  then
    let inner = String.sub s ~pos:1 ~len:(String.length s - 2) in
    String.split inner ~on:','
    |> List.filter_map ~f:(fun item ->
      let item = String.strip item in
      if String.is_empty item then None
      else if String.length item >= 2
              && Char.equal (String.get item 0) '"'
              && Char.equal (String.get item (String.length item - 1)) '"'
      then Some (String.sub item ~pos:1 ~len:(String.length item - 2))
      else Some item)
  else [ s ]

(** Load configuration from TOML file path, with env overrides. *)
let load (path : string) : Schema.t =
  let default = Schema.default in
  (* Read TOML file if it exists *)
  let entries =
    if Sys_unix.file_exists_exn path
    then
      let content = In_channel.read_all path in
      parse_toml content
    else []
  in
  let find = find_entry entries in
  (* Exchange type — must be parsed first to dispatch env var names *)
  let exchange_type =
    match find ~section:"exchange" ~key:"exchange" with
    | Some "alpaca" -> Sibyl_contract.Instrument.Alpaca
    | Some "deribit" -> Sibyl_contract.Instrument.Deribit
    | Some "kalshi" -> Sibyl_contract.Instrument.Kalshi
    | Some "polymarket" -> Sibyl_contract.Instrument.Polymarket
    | _ -> default.exchange.exchange
  in
  (* Exchange config *)
  let paper_mode =
    match exchange_type with
    | Alpaca ->
      (match Sys.getenv "ALPACA_PAPER" with
       | Some "false" -> false
       | Some _ -> true
       | None ->
         (match find ~section:"exchange" ~key:"paper_mode" with
          | Some "false" -> false
          | _ -> true (* Alpaca defaults to paper mode *)))
    | _ ->
      (match find ~section:"exchange" ~key:"paper_mode" with
       | Some "false" -> false
       | _ -> default.exchange.paper_mode)
  in
  let testnet =
    match Sys.getenv "DERIBIT_TESTNET" with
    | Some "false" -> false
    | Some _ -> true
    | None ->
      (match find ~section:"exchange" ~key:"testnet" with
       | Some "false" -> false
       | Some "true" -> true
       | _ -> default.exchange.testnet)
  in
  let api_key =
    match exchange_type with
    | Alpaca ->
      (match Sys.getenv "ALPACA_API_KEY" with
       | Some _ as k -> k
       | None ->
         (match find ~section:"exchange" ~key:"api_key" with
          | Some k -> Some k
          | None -> default.exchange.api_key))
    | Kalshi ->
      (match Sys.getenv "KALSHI_KEY_ID" with
       | Some _ as k -> k
       | None ->
         (match find ~section:"exchange" ~key:"api_key" with
          | Some k -> Some k
          | None -> default.exchange.api_key))
    | Polymarket ->
      (match Sys.getenv "POLYMARKET_API_KEY" with
       | Some _ as k -> k
       | None ->
         (match find ~section:"exchange" ~key:"api_key" with
          | Some k -> Some k
          | None -> default.exchange.api_key))
    | _ ->
      (match Sys.getenv "DERIBIT_CLIENT_ID" with
       | Some _ as k -> k
       | None ->
         (match find ~section:"exchange" ~key:"api_key" with
          | Some k -> Some k
          | None -> default.exchange.api_key))
  in
  let api_secret =
    match exchange_type with
    | Alpaca ->
      (match Sys.getenv "ALPACA_API_SECRET" with
       | Some _ as s -> s
       | None ->
         (match find ~section:"exchange" ~key:"api_secret" with
          | Some s -> Some s
          | None -> default.exchange.api_secret))
    | Kalshi ->
      (match Sys.getenv "KALSHI_PRIVATE_KEY" with
       | Some _ as s -> s
       | None ->
         (match find ~section:"exchange" ~key:"api_secret" with
          | Some s -> Some s
          | None -> default.exchange.api_secret))
    | Polymarket ->
      (match Sys.getenv "POLYMARKET_API_SECRET" with
       | Some _ as s -> s
       | None ->
         (match find ~section:"exchange" ~key:"api_secret" with
          | Some s -> Some s
          | None -> default.exchange.api_secret))
    | _ ->
      (match Sys.getenv "DERIBIT_CLIENT_SECRET" with
       | Some _ as s -> s
       | None ->
         (match find ~section:"exchange" ~key:"api_secret" with
          | Some s -> Some s
          | None -> default.exchange.api_secret))
  in
  let ws_reconnect_max_s =
    match find ~section:"exchange" ~key:"ws_reconnect_max_s" with
    | Some s -> (try Float.of_string s with _ -> default.exchange.ws_reconnect_max_s)
    | None -> default.exchange.ws_reconnect_max_s
  in
  (* Risk config *)
  let max_abs_delta =
    match find ~section:"risk" ~key:"max_abs_delta" with
    | Some s -> (try Float.of_string s with _ -> default.risk.max_abs_delta)
    | None -> default.risk.max_abs_delta
  in
  (* Not validated here: an unknown name must fail LOUDLY at the point of use
     rather than fall back to a default, and the resolver that can say so lives
     in Sibyl_risk, which this library does not depend on. Carrying the string
     keeps the declaration intact for that resolver. *)
  let day_basis =
    match find ~section:"risk" ~key:"day_basis" with
    | Some s -> s
    | None -> default.risk.day_basis
  in
  let max_abs_gamma =
    match find ~section:"risk" ~key:"max_abs_gamma" with
    | Some s -> (try Float.of_string s with _ -> default.risk.max_abs_gamma)
    | None -> default.risk.max_abs_gamma
  in
  let max_abs_vega =
    match find ~section:"risk" ~key:"max_abs_vega" with
    | Some s -> (try Float.of_string s with _ -> default.risk.max_abs_vega)
    | None -> default.risk.max_abs_vega
  in
  let max_concentration =
    match find ~section:"risk" ~key:"max_concentration" with
    | Some s -> (try Float.of_string s with _ -> default.risk.max_concentration)
    | None -> default.risk.max_concentration
  in
  let initial_balance_cents =
    match find ~section:"risk" ~key:"initial_balance_cents" with
    | Some s -> (try Int.of_string s with _ -> default.risk.initial_balance_cents)
    | None -> default.risk.initial_balance_cents
  in
  let max_daily_loss_pct =
    match find ~section:"risk" ~key:"max_daily_loss_pct" with
    | Some s -> (try Float.of_string s with _ -> default.risk.max_daily_loss_pct)
    | None -> default.risk.max_daily_loss_pct
  in
  let max_drawdown_pct =
    match find ~section:"risk" ~key:"max_drawdown_pct" with
    | Some s -> (try Float.of_string s with _ -> default.risk.max_drawdown_pct)
    | None -> default.risk.max_drawdown_pct
  in
  let max_consecutive_errors =
    match find ~section:"risk" ~key:"max_consecutive_errors" with
    | Some s -> (try Int.of_string s with _ -> default.risk.max_consecutive_errors)
    | None -> default.risk.max_consecutive_errors
  in
  let max_position_pct =
    match find ~section:"risk" ~key:"max_position_pct" with
    | Some s -> (try Float.of_string s with _ -> default.risk.max_position_pct)
    | None -> default.risk.max_position_pct
  in
  let max_exposure_pct =
    match find ~section:"risk" ~key:"max_exposure_pct" with
    | Some s -> (try Float.of_string s with _ -> default.risk.max_exposure_pct)
    | None -> default.risk.max_exposure_pct
  in
  let max_underlying_pct =
    match find ~section:"risk" ~key:"max_underlying_pct" with
    | Some s -> (try Float.of_string s with _ -> default.risk.max_underlying_pct)
    | None -> default.risk.max_underlying_pct
  in
  let min_margin_reserve_pct =
    match find ~section:"risk" ~key:"min_margin_reserve_pct" with
    | Some s -> (try Float.of_string s with _ -> default.risk.min_margin_reserve_pct)
    | None -> default.risk.min_margin_reserve_pct
  in
  (* Strategy config *)
  let strategy_name =
    match find ~section:"strategy" ~key:"name" with
    | Some n -> n
    | None -> default.strategy.name
  in
  (* Delta hedge config *)
  let dh_default = Schema.default_delta_hedge in
  let delta_hedge =
    if String.equal strategy_name "delta_hedge"
    then
      let hedge_tolerance =
        match find ~section:"delta_hedge" ~key:"hedge_tolerance" with
        | Some s -> (try Float.of_string s with _ -> dh_default.hedge_tolerance)
        | None -> dh_default.hedge_tolerance
      in
      let hedge_instrument =
        match find ~section:"delta_hedge" ~key:"hedge_instrument" with
        | Some s -> s
        | None -> dh_default.hedge_instrument
      in
      let rebalance_interval_s =
        match find ~section:"delta_hedge" ~key:"rebalance_interval_s" with
        | Some s -> (try Float.of_string s with _ -> dh_default.rebalance_interval_s)
        | None -> dh_default.rebalance_interval_s
      in
      let max_hedge_lots =
        match find ~section:"delta_hedge" ~key:"max_hedge_lots" with
        | Some s -> (try Int.of_string s with _ -> dh_default.max_hedge_lots)
        | None -> dh_default.max_hedge_lots
      in
      Some Schema.{ hedge_tolerance; hedge_instrument; rebalance_interval_s; max_hedge_lots }
    else None
  in
  (* Vol arb config *)
  let va_default = Schema.default_vol_arb in
  let vol_arb =
    if String.equal strategy_name "vol_arb"
    then
      let entry_z =
        match find ~section:"vol_arb" ~key:"entry_z" with
        | Some s -> (try Float.of_string s with _ -> va_default.entry_z)
        | None -> va_default.entry_z
      in
      let exit_z =
        match find ~section:"vol_arb" ~key:"exit_z" with
        | Some s -> (try Float.of_string s with _ -> va_default.exit_z)
        | None -> va_default.exit_z
      in
      let max_lots =
        match find ~section:"vol_arb" ~key:"max_lots" with
        | Some s -> (try Int.of_string s with _ -> va_default.max_lots)
        | None -> va_default.max_lots
      in
      let refit_ticks =
        match find ~section:"vol_arb" ~key:"refit_ticks" with
        | Some s -> (try Int.of_string s with _ -> va_default.refit_ticks)
        | None -> va_default.refit_ticks
      in
      let hedge_instrument =
        match find ~section:"vol_arb" ~key:"hedge_instrument" with
        | Some s -> s
        | None -> va_default.hedge_instrument
      in
      let surface_model =
        match find ~section:"vol_arb" ~key:"surface_model" with
        | Some s -> String.lowercase s
        | None -> va_default.surface_model
      in
      Some Schema.{ entry_z; exit_z; max_lots; refit_ticks; hedge_instrument; surface_model }
    else None
  in
  (* Market maker config — only if strategy is "market_maker" or section present *)
  let mm_default = Schema.default_market_maker in
  let market_maker =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "market_maker") in
    if has_key then
      let gamma =
        match find ~section:"market_maker" ~key:"gamma" with
        | Some s -> (try Float.of_string s with _ -> mm_default.gamma)
        | None -> mm_default.gamma
      in
      let sigma =
        match find ~section:"market_maker" ~key:"sigma" with
        | Some s -> (try Float.of_string s with _ -> mm_default.sigma)
        | None -> mm_default.sigma
      in
      let k =
        match find ~section:"market_maker" ~key:"k" with
        | Some s -> (try Float.of_string s with _ -> mm_default.k)
        | None -> mm_default.k
      in
      let horizon_s =
        match find ~section:"market_maker" ~key:"horizon_s" with
        | Some s -> (try Float.of_string s with _ -> mm_default.horizon_s)
        | None -> mm_default.horizon_s
      in
      let max_position =
        match find ~section:"market_maker" ~key:"max_position" with
        | Some s -> (try Int.of_string s with _ -> mm_default.max_position)
        | None -> mm_default.max_position
      in
      let min_spread_cents =
        match find ~section:"market_maker" ~key:"min_spread_cents" with
        | Some s -> (try Int.of_string s with _ -> mm_default.min_spread_cents)
        | None -> mm_default.min_spread_cents
      in
      let skew_factor =
        match find ~section:"market_maker" ~key:"skew_factor" with
        | Some s -> (try Float.of_string s with _ -> mm_default.skew_factor)
        | None -> mm_default.skew_factor
      in
      let mm_instrument =
        match find ~section:"market_maker" ~key:"mm_instrument" with
        | Some s -> s
        | None -> mm_default.mm_instrument
      in
      let refresh_threshold_pct =
        match find ~section:"market_maker" ~key:"refresh_threshold_pct" with
        | Some s -> (try Float.of_string s with _ -> mm_default.refresh_threshold_pct)
        | None -> mm_default.refresh_threshold_pct
      in
      let adverse_threshold_bps =
        match find ~section:"market_maker" ~key:"adverse_threshold_bps" with
        | Some s -> (try Float.of_string s with _ -> mm_default.adverse_threshold_bps)
        | None -> mm_default.adverse_threshold_bps
      in
      let adverse_eval_delay_s =
        match find ~section:"market_maker" ~key:"adverse_eval_delay_s" with
        | Some s -> (try Float.of_string s with _ -> mm_default.adverse_eval_delay_s)
        | None -> mm_default.adverse_eval_delay_s
      in
      let adverse_spread_mult =
        match find ~section:"market_maker" ~key:"adverse_spread_mult" with
        | Some s -> (try Float.of_string s with _ -> mm_default.adverse_spread_mult)
        | None -> mm_default.adverse_spread_mult
      in
      Some Schema.{ gamma; sigma; k; horizon_s; max_position; min_spread_cents
                   ; skew_factor; mm_instrument; refresh_threshold_pct
                   ; adverse_threshold_bps; adverse_eval_delay_s; adverse_spread_mult }
    else None
  in
  (* Deep hedger config *)
  let dh2_default = Schema.default_deep_hedger in
  let deep_hedger =
    if String.equal strategy_name "deep_hedger"
    then
      let hedge_instrument =
        match find ~section:"deep_hedger" ~key:"hedge_instrument" with
        | Some s -> s
        | None -> dh2_default.hedge_instrument
      in
      let max_hedge_lots =
        match find ~section:"deep_hedger" ~key:"max_hedge_lots" with
        | Some s -> (try Int.of_string s with _ -> dh2_default.max_hedge_lots)
        | None -> dh2_default.max_hedge_lots
      in
      let weights_path =
        match find ~section:"deep_hedger" ~key:"weights_path" with
        | Some s -> s
        | None -> dh2_default.weights_path
      in
      let normalizer_path =
        match find ~section:"deep_hedger" ~key:"normalizer_path" with
        | Some s -> s
        | None -> dh2_default.normalizer_path
      in
      let window_size =
        match find ~section:"deep_hedger" ~key:"window_size" with
        | Some s -> (try Int.of_string s with _ -> dh2_default.window_size)
        | None -> dh2_default.window_size
      in
      let cost_bps =
        match find ~section:"deep_hedger" ~key:"cost_bps" with
        | Some s -> (try Float.of_string s with _ -> dh2_default.cost_bps)
        | None -> dh2_default.cost_bps
      in
      let fallback_tolerance =
        match find ~section:"deep_hedger" ~key:"fallback_tolerance" with
        | Some s -> (try Float.of_string s with _ -> dh2_default.fallback_tolerance)
        | None -> dh2_default.fallback_tolerance
      in
      let rebalance_interval_s =
        match find ~section:"deep_hedger" ~key:"rebalance_interval_s" with
        | Some s -> (try Float.of_string s with _ -> dh2_default.rebalance_interval_s)
        | None -> dh2_default.rebalance_interval_s
      in
      Some Schema.{ hedge_instrument; max_hedge_lots; weights_path; normalizer_path
                   ; window_size; cost_bps; fallback_tolerance; rebalance_interval_s }
    else None
  in
  (* Edge harvester config *)
  let eh_default = Schema.default_edge_harvester in
  let edge_harvester =
    if String.equal strategy_name "edge_harvester"
    then
      let min_net_edge_cents =
        match find ~section:"edge_harvester" ~key:"min_net_edge_cents" with
        | Some s -> (try Int.of_string s with _ -> eh_default.min_net_edge_cents)
        | None -> eh_default.min_net_edge_cents
      in
      let max_simultaneous_positions =
        match find ~section:"edge_harvester" ~key:"max_simultaneous_positions" with
        | Some s -> (try Int.of_string s with _ -> eh_default.max_simultaneous_positions)
        | None -> eh_default.max_simultaneous_positions
      in
      let max_position_per_contract =
        match find ~section:"edge_harvester" ~key:"max_position_per_contract" with
        | Some s -> (try Int.of_string s with _ -> eh_default.max_position_per_contract)
        | None -> eh_default.max_position_per_contract
      in
      let kelly_fraction_cap =
        match find ~section:"edge_harvester" ~key:"kelly_fraction_cap" with
        | Some s -> (try Float.of_string s with _ -> eh_default.kelly_fraction_cap)
        | None -> eh_default.kelly_fraction_cap
      in
      let bankroll_cents =
        match find ~section:"edge_harvester" ~key:"bankroll_cents" with
        | Some s -> (try Int.of_string s with _ -> eh_default.bankroll_cents)
        | None -> eh_default.bankroll_cents
      in
      let exit_edge_cents =
        match find ~section:"edge_harvester" ~key:"exit_edge_cents" with
        | Some s -> (try Int.of_string s with _ -> eh_default.exit_edge_cents)
        | None -> eh_default.exit_edge_cents
      in
      let scan_stale_seconds =
        match find ~section:"edge_harvester" ~key:"scan_stale_seconds" with
        | Some s -> (try Float.of_string s with _ -> eh_default.scan_stale_seconds)
        | None -> eh_default.scan_stale_seconds
      in
      Some Schema.{ min_net_edge_cents; max_simultaneous_positions
                   ; max_position_per_contract; kelly_fraction_cap; bankroll_cents
                   ; exit_edge_cents; scan_stale_seconds }
    else None
  in
  (* PIN model config — only Some if [pin_model] section has at least one key *)
  let pin_default = Schema.default_pin_model in
  let pin_model =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "pin_model") in
    if has_key then
      let window =
        match find ~section:"pin_model" ~key:"window" with
        | Some s -> (try Int.of_string s with _ -> pin_default.window)
        | None -> pin_default.window
      in
      let bucket_size =
        match find ~section:"pin_model" ~key:"bucket_size" with
        | Some s -> (try Int.of_string s with _ -> pin_default.bucket_size)
        | None -> pin_default.bucket_size
      in
      let pin_threshold =
        match find ~section:"pin_model" ~key:"pin_threshold" with
        | Some s -> (try Float.of_string s with _ -> pin_default.pin_threshold)
        | None -> pin_default.pin_threshold
      in
      let min_observations =
        match find ~section:"pin_model" ~key:"min_observations" with
        | Some s -> (try Int.of_string s with _ -> pin_default.min_observations)
        | None -> pin_default.min_observations
      in
      Some Schema.{ window; bucket_size; pin_threshold; min_observations }
    else None
  in
  (* VPIN config — only Some if [vpin] section has at least one key *)
  let vpin_default = Schema.default_vpin in
  let vpin =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "vpin") in
    if has_key then
      let bucket_volume =
        match find ~section:"vpin" ~key:"bucket_volume" with
        | Some s -> (try Int.of_string s with _ -> vpin_default.bucket_volume)
        | None -> vpin_default.bucket_volume
      in
      let n_buckets =
        match find ~section:"vpin" ~key:"n_buckets" with
        | Some s -> (try Int.of_string s with _ -> vpin_default.n_buckets)
        | None -> vpin_default.n_buckets
      in
      let toxicity_threshold =
        match find ~section:"vpin" ~key:"toxicity_threshold" with
        | Some s -> (try Float.of_string s with _ -> vpin_default.toxicity_threshold)
        | None -> vpin_default.toxicity_threshold
      in
      let scale_threshold =
        match find ~section:"vpin" ~key:"scale_threshold" with
        | Some s -> (try Float.of_string s with _ -> vpin_default.scale_threshold)
        | None -> vpin_default.scale_threshold
      in
      let min_scale =
        match find ~section:"vpin" ~key:"min_scale" with
        | Some s -> (try Float.of_string s with _ -> vpin_default.min_scale)
        | None -> vpin_default.min_scale
      in
      Some Schema.{ bucket_volume; n_buckets; toxicity_threshold; scale_threshold; min_scale }
    else None
  in
  (* Execution config — only Some if [execution] section has at least one key *)
  let exec_default = Schema.default_execution in
  let execution =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "execution") in
    if has_key then
      let slice_threshold =
        match find ~section:"execution" ~key:"slice_threshold" with
        | Some s -> (try Int.of_string s with _ -> exec_default.slice_threshold)
        | None -> exec_default.slice_threshold
      in
      let risk_aversion =
        match find ~section:"execution" ~key:"risk_aversion" with
        | Some s -> (try Float.of_string s with _ -> exec_default.risk_aversion)
        | None -> exec_default.risk_aversion
      in
      let temporary_impact =
        match find ~section:"execution" ~key:"temporary_impact" with
        | Some s -> (try Float.of_string s with _ -> exec_default.temporary_impact)
        | None -> exec_default.temporary_impact
      in
      let permanent_impact =
        match find ~section:"execution" ~key:"permanent_impact" with
        | Some s -> (try Float.of_string s with _ -> exec_default.permanent_impact)
        | None -> exec_default.permanent_impact
      in
      let volatility =
        match find ~section:"execution" ~key:"volatility" with
        | Some s -> (try Float.of_string s with _ -> exec_default.volatility)
        | None -> exec_default.volatility
      in
      let n_steps =
        match find ~section:"execution" ~key:"n_steps" with
        | Some s -> (try Int.of_string s with _ -> exec_default.n_steps)
        | None -> exec_default.n_steps
      in
      let algorithm =
        match find ~section:"execution" ~key:"algorithm" with
        | Some s -> s
        | None -> exec_default.algorithm
      in
      Some Schema.{ slice_threshold; risk_aversion; temporary_impact
                   ; permanent_impact; volatility; n_steps; algorithm }
    else None
  in
  (* Kyle Lambda config *)
  let kl_default = Schema.default_kyle_lambda in
  let kyle_lambda =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "kyle_lambda") in
    if has_key then
      let window =
        match find ~section:"kyle_lambda" ~key:"window" with
        | Some s -> (try Int.of_string s with _ -> kl_default.window)
        | None -> kl_default.window
      in
      let min_observations =
        match find ~section:"kyle_lambda" ~key:"min_observations" with
        | Some s -> (try Int.of_string s with _ -> kl_default.min_observations)
        | None -> kl_default.min_observations
      in
      let regularization =
        match find ~section:"kyle_lambda" ~key:"regularization" with
        | Some s -> (try Float.of_string s with _ -> kl_default.regularization)
        | None -> kl_default.regularization
      in
      Some Schema.{ window; min_observations; regularization }
    else None
  in
  (* Propagator config *)
  let prop_default = Schema.default_propagator in
  let propagator =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "propagator") in
    if has_key then
      let eta =
        match find ~section:"propagator" ~key:"eta" with
        | Some s -> (try Float.of_string s with _ -> prop_default.eta)
        | None -> prop_default.eta
      in
      let delta =
        match find ~section:"propagator" ~key:"delta" with
        | Some s -> (try Float.of_string s with _ -> prop_default.delta)
        | None -> prop_default.delta
      in
      let gamma =
        match find ~section:"propagator" ~key:"gamma" with
        | Some s -> (try Float.of_string s with _ -> prop_default.gamma)
        | None -> prop_default.gamma
      in
      let min_calibration_fills =
        match find ~section:"propagator" ~key:"min_calibration_fills" with
        | Some s -> (try Int.of_string s with _ -> prop_default.min_calibration_fills)
        | None -> prop_default.min_calibration_fills
      in
      let recalibrate_interval =
        match find ~section:"propagator" ~key:"recalibrate_interval" with
        | Some s -> (try Int.of_string s with _ -> prop_default.recalibrate_interval)
        | None -> prop_default.recalibrate_interval
      in
      Some Schema.{ eta; delta; gamma; min_calibration_fills; recalibrate_interval }
    else None
  in
  (* Feed metrics config *)
  let fm_default = Schema.default_feed_metrics in
  let feed_metrics =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "feed_metrics") in
    if has_key then
      let window =
        match find ~section:"feed_metrics" ~key:"window" with
        | Some s -> (try Int.of_string s with _ -> fm_default.window)
        | None -> fm_default.window
      in
      let report_interval =
        match find ~section:"feed_metrics" ~key:"report_interval" with
        | Some s -> (try Int.of_string s with _ -> fm_default.report_interval)
        | None -> fm_default.report_interval
      in
      Some Schema.{ window; report_interval }
    else None
  in
  (* General config *)
  let instruments =
    match find ~section:"general" ~key:"instruments" with
    | Some s -> parse_string_list s
    | None -> default.instruments
  in
  let checkpoint_path =
    match find ~section:"general" ~key:"checkpoint_path" with
    | Some p -> p
    | None -> default.checkpoint_path
  in
  let log_level =
    match find ~section:"general" ~key:"log_level" with
    | Some l -> l
    | None -> default.log_level
  in
  let log_path =
    match find ~section:"general" ~key:"log_path" with
    | Some p -> Some p
    | None -> default.log_path
  in
  let rate =
    match find ~section:"general" ~key:"rate" with
    | Some s -> (try Float.of_string s with _ -> default.rate)
    | None -> default.rate
  in
  let stale_order_threshold_s =
    match find ~section:"general" ~key:"stale_order_threshold_s" with
    | Some s -> (try Float.of_string s with _ -> default.stale_order_threshold_s)
    | None -> default.stale_order_threshold_s
  in
  let margin_cache_ttl_s =
    match find ~section:"general" ~key:"margin_cache_ttl_s" with
    | Some s -> (try Float.of_string s with _ -> default.margin_cache_ttl_s)
    | None -> default.margin_cache_ttl_s
  in
  let flatten_on_shutdown =
    match find ~section:"general" ~key:"flatten_on_shutdown" with
    | Some "false" -> false
    | Some "true" -> true
    | _ -> default.flatten_on_shutdown
  in
  let backtest_data_path =
    match find ~section:"general" ~key:"backtest_data_path" with
    | Some p -> Some p
    | None -> default.backtest_data_path
  in
  let backtest_snapshots =
    match find ~section:"general" ~key:"backtest_snapshots" with
    | Some s -> (try Some (Int.of_string s) with _ -> default.backtest_snapshots)
    | None -> default.backtest_snapshots
  in
  let backtest_start_price =
    match find ~section:"general" ~key:"backtest_start_price" with
    | Some s -> (try Some (Int.of_string s) with _ -> default.backtest_start_price)
    | None -> default.backtest_start_price
  in
  let backtest_output_path =
    match find ~section:"general" ~key:"backtest_output_path" with
    | Some p -> Some p
    | None -> default.backtest_output_path
  in
  (* Liquidity gate config *)
  let liq_default = Schema.default_liquidity in
  let liquidity =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "liquidity") in
    if has_key then
      let max_spread_pct =
        match find ~section:"liquidity" ~key:"max_spread_pct" with
        | Some s -> (try Float.of_string s with _ -> liq_default.max_spread_pct)
        | None -> liq_default.max_spread_pct
      in
      let min_depth_contracts =
        match find ~section:"liquidity" ~key:"min_depth_contracts" with
        | Some s -> (try Int.of_string s with _ -> liq_default.min_depth_contracts)
        | None -> liq_default.min_depth_contracts
      in
      let scale_threshold_pct =
        match find ~section:"liquidity" ~key:"scale_threshold_pct" with
        | Some s -> (try Float.of_string s with _ -> liq_default.scale_threshold_pct)
        | None -> liq_default.scale_threshold_pct
      in
      let min_scale =
        match find ~section:"liquidity" ~key:"min_scale" with
        | Some s -> (try Float.of_string s with _ -> liq_default.min_scale)
        | None -> liq_default.min_scale
      in
      let enforce =
        match find ~section:"liquidity" ~key:"enforce" with
        | Some "false" -> false
        | Some "true" -> true
        | _ -> liq_default.enforce
      in
      Some Schema.{ max_spread_pct; min_depth_contracts; scale_threshold_pct; min_scale; enforce }
    else None
  in
  (* Data quality gate config *)
  let dq_default = Schema.default_data_quality in
  let data_quality =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "data_quality") in
    if has_key then
      let max_signal_age_s =
        match find ~section:"data_quality" ~key:"max_signal_age_s" with
        | Some s -> (try Float.of_string s with _ -> dq_default.max_signal_age_s)
        | None -> dq_default.max_signal_age_s
      in
      let max_orderbook_age_s =
        match find ~section:"data_quality" ~key:"max_orderbook_age_s" with
        | Some s -> (try Float.of_string s with _ -> dq_default.max_orderbook_age_s)
        | None -> dq_default.max_orderbook_age_s
      in
      let max_price_change_pct =
        match find ~section:"data_quality" ~key:"max_price_change_pct" with
        | Some s -> (try Float.of_string s with _ -> dq_default.max_price_change_pct)
        | None -> dq_default.max_price_change_pct
      in
      let enforce =
        match find ~section:"data_quality" ~key:"enforce" with
        | Some "false" -> false
        | Some "true" -> true
        | _ -> dq_default.enforce
      in
      Some Schema.{ max_signal_age_s; max_orderbook_age_s; max_price_change_pct; enforce }
    else None
  in
  (* CVaR gate config *)
  let cv_default = Schema.default_cvar in
  let cvar =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "cvar") in
    if has_key then
      let confidence =
        match find ~section:"cvar" ~key:"confidence" with
        | Some s -> (try Float.of_string s with _ -> cv_default.confidence)
        | None -> cv_default.confidence
      in
      let threshold_quantile =
        match find ~section:"cvar" ~key:"threshold_quantile" with
        | Some s -> (try Float.of_string s with _ -> cv_default.threshold_quantile)
        | None -> cv_default.threshold_quantile
      in
      let min_observations =
        match find ~section:"cvar" ~key:"min_observations" with
        | Some s -> (try Int.of_string s with _ -> cv_default.min_observations)
        | None -> cv_default.min_observations
      in
      let elevated_cvar_cents =
        match find ~section:"cvar" ~key:"elevated_cvar_cents" with
        | Some s -> (try Int.of_string s with _ -> cv_default.elevated_cvar_cents)
        | None -> cv_default.elevated_cvar_cents
      in
      let extreme_cvar_cents =
        match find ~section:"cvar" ~key:"extreme_cvar_cents" with
        | Some s -> (try Int.of_string s with _ -> cv_default.extreme_cvar_cents)
        | None -> cv_default.extreme_cvar_cents
      in
      let window_days =
        match find ~section:"cvar" ~key:"window_days" with
        | Some s -> (try Int.of_string s with _ -> cv_default.window_days)
        | None -> cv_default.window_days
      in
      let refit_interval =
        match find ~section:"cvar" ~key:"refit_interval" with
        | Some s -> (try Int.of_string s with _ -> cv_default.refit_interval)
        | None -> cv_default.refit_interval
      in
      let equity_cents =
        match find ~section:"cvar" ~key:"equity_cents" with
        | Some s -> (try Int.of_string s with _ -> cv_default.equity_cents)
        | None -> cv_default.equity_cents
      in
      Some Schema.{ confidence; threshold_quantile; min_observations
                   ; elevated_cvar_cents; extreme_cvar_cents; window_days
                   ; refit_interval; equity_cents }
    else None
  in
  let fc_default = Schema.default_flash_crash in
  let flash_crash =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "flash_crash") in
    if has_key then
      let cusum_threshold =
        match find ~section:"flash_crash" ~key:"cusum_threshold" with
        | Some s -> (try Float.of_string s with _ -> fc_default.cusum_threshold)
        | None -> fc_default.cusum_threshold
      in
      let cusum_drift =
        match find ~section:"flash_crash" ~key:"cusum_drift" with
        | Some s -> (try Float.of_string s with _ -> fc_default.cusum_drift)
        | None -> fc_default.cusum_drift
      in
      let vpin_threshold =
        match find ~section:"flash_crash" ~key:"vpin_threshold" with
        | Some s -> (try Float.of_string s with _ -> fc_default.vpin_threshold)
        | None -> fc_default.vpin_threshold
      in
      let spread_multiplier =
        match find ~section:"flash_crash" ~key:"spread_multiplier" with
        | Some s -> (try Float.of_string s with _ -> fc_default.spread_multiplier)
        | None -> fc_default.spread_multiplier
      in
      let cooldown_s =
        match find ~section:"flash_crash" ~key:"cooldown_s" with
        | Some s -> (try Float.of_string s with _ -> fc_default.cooldown_s)
        | None -> fc_default.cooldown_s
      in
      let spread_baseline_window =
        match find ~section:"flash_crash" ~key:"spread_baseline_window" with
        | Some s -> (try Int.of_string s with _ -> fc_default.spread_baseline_window)
        | None -> fc_default.spread_baseline_window
      in
      let enabled =
        match find ~section:"flash_crash" ~key:"enabled" with
        | Some s -> (try Bool.of_string s with _ -> fc_default.enabled)
        | None -> fc_default.enabled
      in
      Some Schema.{ cusum_threshold; cusum_drift; vpin_threshold; spread_multiplier
                   ; cooldown_s; spread_baseline_window; enabled }
    else None
  in
  let reg_default = Schema.default_regime in
  let regime =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "regime") in
    if has_key then
      let max_stale_s =
        match find ~section:"regime" ~key:"max_stale_s" with
        | Some s -> (try Float.of_string s with _ -> reg_default.max_stale_s)
        | None -> reg_default.max_stale_s
      in
      let vol_short_window =
        match find ~section:"regime" ~key:"vol_short_window" with
        | Some s -> (try Int.of_string s with _ -> reg_default.vol_short_window)
        | None -> reg_default.vol_short_window
      in
      let vol_long_window =
        match find ~section:"regime" ~key:"vol_long_window" with
        | Some s -> (try Int.of_string s with _ -> reg_default.vol_long_window)
        | None -> reg_default.vol_long_window
      in
      let enabled =
        match find ~section:"regime" ~key:"enabled" with
        | Some s -> (try Bool.of_string s with _ -> reg_default.enabled)
        | None -> reg_default.enabled
      in
      Some Schema.{ max_stale_s; vol_short_window; vol_long_window; enabled }
    else None
  in
  (* Margin gate config *)
  let mg_default = Schema.default_margin_gate in
  let margin_gate =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "margin_gate") in
    if has_key then
      let warn_threshold =
        match find ~section:"margin_gate" ~key:"warn_threshold" with
        | Some s -> (try Float.of_string s with _ -> mg_default.warn_threshold)
        | None -> mg_default.warn_threshold
      in
      let block_threshold =
        match find ~section:"margin_gate" ~key:"block_threshold" with
        | Some s -> (try Float.of_string s with _ -> mg_default.block_threshold)
        | None -> mg_default.block_threshold
      in
      let min_scale =
        match find ~section:"margin_gate" ~key:"min_scale" with
        | Some s -> (try Float.of_string s with _ -> mg_default.min_scale)
        | None -> mg_default.min_scale
      in
      let enabled =
        match find ~section:"margin_gate" ~key:"enabled" with
        | Some s -> (try Bool.of_string s with _ -> mg_default.enabled)
        | None -> mg_default.enabled
      in
      Some Schema.{ warn_threshold; block_threshold; min_scale; enabled }
    else None
  in
  (* Cycle timeout *)
  let cycle_timeout_s =
    match find ~section:"general" ~key:"cycle_timeout_s" with
    | Some s -> (try Float.of_string s with _ -> default.cycle_timeout_s)
    | None -> default.cycle_timeout_s
  in
  (* IPC heartbeat timeout *)
  let ipc_heartbeat_timeout_s =
    match find ~section:"ipc" ~key:"heartbeat_timeout_s" with
    | Some s -> (try Float.of_string s with _ -> default.ipc_heartbeat_timeout_s)
    | None -> default.ipc_heartbeat_timeout_s
  in
  (* Shared ML-signal admission. The TTL also applies to covered call when
     the optional general signal consumer is disabled. Explicit bad values fail. *)
  let sc_default = Schema.default_signal_consumer in
  let signal_consumer =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "signal_consumer") in
    if has_key then
      let integer key default =
        match find ~section:"signal_consumer" ~key with
        | None -> default
        | Some raw -> (try Int.of_string raw with _ ->
            failwith (sprintf "config [signal_consumer] %s must be an integer" key)) in
      let default_quantity = integer "default_quantity" sc_default.default_quantity in
      let max_quantity = integer "max_quantity" sc_default.max_quantity in
      if default_quantity <= 0 || max_quantity < default_quantity then
        failwith "config [signal_consumer] requires 0 < default_quantity <= max_quantity";
      let max_age_s = match find ~section:"signal_consumer" ~key:"max_age_s" with
        | None -> sc_default.max_age_s
        | Some raw -> (try Float.of_string raw with _ ->
            failwith "config [signal_consumer] max_age_s must be finite and positive") in
      if not (Float.is_finite max_age_s) || Float.(max_age_s <= 0.) then
        failwith "config [signal_consumer] max_age_s must be finite and positive";
      let enabled =
        match find ~section:"signal_consumer" ~key:"enabled" with
        | Some s -> (try Bool.of_string s with _ -> sc_default.enabled)
        | None -> sc_default.enabled
      in
      Some Schema.{ default_quantity; max_quantity; max_age_s; enabled }
    else None
  in
  (* Reconciliation config *)
  let rc_default = Schema.default_reconciliation in
  let reconciliation =
    let has_key = List.exists entries ~f:(fun (s, _, _) -> String.equal s "reconciliation") in
    if has_key then
      let interval =
        match find ~section:"reconciliation" ~key:"interval" with
        | Some s -> (try Int.of_string s with _ -> rc_default.interval)
        | None -> rc_default.interval
      in
      let flatten_mismatches =
        match find ~section:"reconciliation" ~key:"flatten_mismatches" with
        | Some s -> (try Bool.of_string s with _ -> rc_default.flatten_mismatches)
        | None -> rc_default.flatten_mismatches
      in
      Some Schema.{ interval; flatten_mismatches }
    else None
  in
  (* Cash-secured-put gate overrides, from a [csp] section (the same
     one-section-per-strategy shape as [delta_hedge] / [vol_arb]).  Every field
     is an OPTION: absent means "keep Csp_strategy.default_config's value", so
     this parser holds no copy of the defaults and cannot drift from them.

     Parsed for "csp" and "cash_secured_put", the two names bin/main.ml
     dispatches the strategy on.  Before #2249 there was no path at all from the
     TOML to these gates — main.ml passed Csp_strategy.default_config verbatim,
     so conviction_min sat frozen at 0.60 while the config file's [strategy]
     block described it in comments only. *)
  let csp =
    let is_csp =
      String.equal strategy_name "csp" || String.equal strategy_name "cash_secured_put"
    in
    let has_section = List.exists entries ~f:(fun (s, _, _) -> String.equal s "csp") in
    if not (is_csp && has_section) then None
    else begin
      (* A malformed value is REFUSED, not silently defaulted: an operator who
         mistypes conviction_min must not get 0.60 back with no word about it. *)
      let parse_opt key ~of_string ~kind =
        match find ~section:"csp" ~key with
        | None -> None
        | Some s ->
          (match Option.try_with (fun () -> of_string s) with
           | Some v -> Some v
           | None ->
             failwith (sprintf "config [csp] %s = %S is not a valid %s" key s kind))
      in
      (* `Float.of_string` HAPPILY accepts "nan" and "inf", and neither is
         malformed, so the refuse-bad-values branch above waves them through.
         Either one silently disables the gate it configures: `x < nan` and
         `x > inf` are both false, so `festina_max_age_hours = inf` turns off
         the entire staleness guard and `iv_rank_min = nan` passes every name.
         A gate you can disable with one word nobody reads is the bug class
         this section exists to close. *)
      let f key =
        match parse_opt key ~of_string:Float.of_string ~kind:"float" with
        | Some v when not (Float.is_finite v) ->
          failwith
            (sprintf
               "config [csp] %s = %g is not finite — nan/inf silently disable the \
                gate they configure"
               key v)
        | other -> other
      in
      let i key = parse_opt key ~of_string:Int.of_string ~kind:"int" in
      let b key = parse_opt key ~of_string:Bool.of_string ~kind:"bool" in
      Some
        Schema.
          { iv_rank_min = f "iv_rank_min"
          ; conviction_min = f "conviction_min"
          ; delta_target = f "delta_target"
          ; max_positions = i "max_positions"
          ; min_premium_cents = i "min_premium_cents"
          ; max_csp_per_sector = i "max_csp_per_sector"
          ; festina_max_age_hours = f "festina_max_age_hours"
          ; require_festina = b "require_festina"
          ; earnings_premium_mult = f "earnings_premium_mult"
          }
    end
  in
  { exchange =
      { exchange = exchange_type
      ; paper_mode
      ; api_key
      ; api_secret
      ; testnet
      ; ws_reconnect_max_s
      }
  ; risk =
      { max_abs_delta
      ; max_abs_gamma
      ; max_abs_vega
      ; max_concentration
      ; initial_balance_cents
      ; max_daily_loss_pct
      ; max_drawdown_pct
      ; max_consecutive_errors
      ; max_position_pct
      ; max_exposure_pct
      ; max_underlying_pct
      ; min_margin_reserve_pct
      ; day_basis
      }
  ; strategy =
      { name = strategy_name
      ; params = []
      ; delta_hedge
      ; vol_arb
      ; market_maker
      ; deep_hedger
      ; edge_harvester
      ; csp
      }
  ; instruments
  ; checkpoint_path
  ; log_level
  ; log_path
  ; rate
  ; vpin
  ; execution
  ; kyle_lambda
  ; propagator
  ; feed_metrics
  ; pin_model
  ; stale_order_threshold_s
  ; margin_cache_ttl_s
  ; flatten_on_shutdown
  ; backtest_data_path
  ; backtest_snapshots
  ; backtest_start_price
  ; backtest_output_path
  ; liquidity
  ; data_quality
  ; cvar
  ; flash_crash
  ; regime
  ; signal_consumer
  ; reconciliation
  ; margin_gate
  ; cycle_timeout_s
  ; ipc_heartbeat_timeout_s
  }

let default = Schema.default
