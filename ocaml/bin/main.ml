(** Sibyl-DX CLI — derivatives trading system.

    Built with Core_command for structured argument parsing.

    Usage:
      sibyl-dx price -spot 95000 -strike 100000 -vol 0.65
      sibyl-dx iv -spot 95000 -strike 100000 -price 5000
      sibyl-dx risk -show
      sibyl-dx paper -config configs/paper_delta_hedge.toml
      sibyl-dx live -config configs/testnet_delta_hedge.toml
      sibyl-dx status -checkpoint data/dx_paper_checkpoint.json *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_pricing

(* Note: We do NOT open Async at top level because it shadows printf
   with a buffered Async.Writer version that won't flush in Command.basic.
   Async is opened only in the async blocks. *)

(* ── Price subcommand ────────────────────────── *)

let price_command =
  Command.basic
    ~summary:"Price an option and compute Greeks"
    (let%map_open.Command spot =
       flag "-spot" (required float) ~doc:"FLOAT Spot price (dollars)"
     and strike =
       flag "-strike" (required float) ~doc:"FLOAT Strike price (dollars)"
     and vol = flag "-vol" (required float) ~doc:"FLOAT Implied volatility (e.g. 0.65)"
     and tte =
       flag
         "-tte"
         (optional_with_default 30.0 float)
         ~doc:"FLOAT Time to expiry in days (default: 30)"
     and rate =
       flag
         "-rate"
         (optional_with_default 0.05 float)
         ~doc:"FLOAT Risk-free rate (default: 0.05)"
     and is_put =
       flag "-put" no_arg ~doc:" Price a put (default: call)"
     in
     fun () ->
       let option_type = if is_put then Put else Call in
       let params =
         Black_scholes.
           { spot
           ; strike
           ; tte = tte /. 365.0
           ; vol
           ; rate
           ; option_type
           }
       in
       match Black_scholes.price_and_greeks params with
       | Ok result ->
         let ot_str = match option_type with Call -> "CALL" | Put -> "PUT" in
         printf "\n";
         printf "  Instrument : %s %.0f %s\n" "—" strike ot_str;
         printf "  Spot       : $%.2f\n" spot;
         printf "  Strike     : $%.2f\n" strike;
         printf "  Vol        : %.1f%%\n" (vol *. 100.0);
         printf "  TTE        : %.1f days\n" tte;
         printf "  Rate       : %.2f%%\n" (rate *. 100.0);
         printf "\n";
         printf "  Price      : $%.4f\n" result.price;
         printf "  Greeks     : %s\n" (Sibyl_contract.Greeks.to_string result.greeks);
         printf "\n"
       | Error e ->
         eprintf "Error: %s\n" (Sexp.to_string_hum (Black_scholes.sexp_of_error e)))

(* ── IV subcommand ───────────────────────────── *)

let iv_command =
  Command.basic
    ~summary:"Compute implied volatility from market price"
    (let%map_open.Command spot =
       flag "-spot" (required float) ~doc:"FLOAT Spot price"
     and strike = flag "-strike" (required float) ~doc:"FLOAT Strike price"
     and market_price =
       flag "-price" (required float) ~doc:"FLOAT Market price of the option"
     and tte =
       flag
         "-tte"
         (optional_with_default 30.0 float)
         ~doc:"FLOAT Time to expiry in days (default: 30)"
     and rate =
       flag
         "-rate"
         (optional_with_default 0.05 float)
         ~doc:"FLOAT Risk-free rate (default: 0.05)"
     and is_put = flag "-put" no_arg ~doc:" Compute IV for a put (default: call)" in
     fun () ->
       let option_type = if is_put then Put else Call in
       match
         Black_scholes.implied_vol
           ~spot
           ~strike
           ~tte:(tte /. 365.0)
           ~rate
           ~option_type
           ~market_price
           ()
       with
       | Some iv ->
         printf "\n  Implied Vol : %.4f (%.2f%%)\n\n" iv (iv *. 100.0)
       | None ->
         eprintf "Error: IV solver did not converge\n")

(* ── Risk subcommand ─────────────────────────── *)

let risk_command =
  Command.basic
    ~summary:"Show risk state (portfolio Greeks, limits)"
    (let%map_open.Command _show =
       flag "-show" no_arg ~doc:" Show current risk state"
     in
     fun () ->
       let limits = Sibyl_risk.Greeks_risk.default_limits in
       printf "\n";
       printf "  Risk Limits (Phase 1 defaults):\n";
       printf "    Max |Δ|  : %.0f\n" limits.max_abs_delta;
       printf "    Max |Γ|  : %.0f\n" limits.max_abs_gamma;
       printf "    Max |ν|  : %.0f\n" limits.max_abs_vega;
       printf "    Max conc : %.0f%%\n" (limits.max_concentration *. 100.0);
       printf "\n";
       printf "  Portfolio Greeks: (no positions)\n";
       printf "    %s\n" (Sibyl_contract.Greeks.to_string Sibyl_contract.Greeks.zero);
       printf "\n")

(* ── Status subcommand — read and display checkpoint ── *)

let status_command =
  Command.basic
    ~summary:"Display checkpoint status (positions, balance, counters)"
    (let%map_open.Command checkpoint_path =
       flag "-checkpoint"
         (optional_with_default "data/dx_paper_checkpoint.json" string)
         ~doc:"PATH Checkpoint file (default: data/dx_paper_checkpoint.json)"
     in
     fun () ->
       match Sibyl_trading.Checkpoint.load ~path:checkpoint_path with
       | Error e ->
         eprintf "Error loading checkpoint: %s\n" e
       | Ok None ->
         printf "\n  No checkpoint found at %s\n\n" checkpoint_path
       | Ok (Some ckpt) ->
         printf "\n";
         printf "  Sibyl-DX Checkpoint Status\n";
         printf "  Saved at   : %s\n" ckpt.saved_at;
         printf "  Cycles     : %d\n" ckpt.cycle_count;
         printf "  Orders     : %d\n" ckpt.total_orders;
         printf "  Balance    : $%d.%02d\n"
           (ckpt.available_cents / 100) (ckpt.available_cents mod 100);
         printf "  Equity     : $%d.%02d\n"
           (ckpt.total_equity_cents / 100) (ckpt.total_equity_cents mod 100);
         printf "  Positions  : %d\n" (List.length ckpt.positions);
         List.iter ckpt.positions ~f:(fun p ->
           printf "    %s: qty=%d avg=$%d.%02d\n"
             (instrument_to_string p.instrument)
             p.quantity
             (p.avg_price_cents / 100)
             (Int.abs p.avg_price_cents mod 100));
         (* Show kill switch state if present *)
         (match ckpt.kill_switch_state with
          | Some ks_json ->
            printf "  Kill Switch:\n";
            (match ks_json with
             | `Assoc fields ->
               List.iter fields ~f:(fun (k, v) ->
                 match v with
                 | `Bool b -> printf "    %s: %b\n" k b
                 | `String s -> printf "    %s: %s\n" k s
                 | `Int i -> printf "    %s: %d\n" k i
                 | `Null -> printf "    %s: null\n" k
                 | _ -> ())
             | _ -> ())
          | None -> ());
         printf "\n")

(** Parse instrument name based on configured exchange. *)
let parse_instrument_for_exchange ~(exchange : exchange) name =
  match exchange with
  | Alpaca -> Sibyl_exchange.Alpaca.parse_instrument_name name
  | Kalshi | Polymarket ->
    Some (Binary { contract_id = name; domain = "unknown"; exchange })
  | _ -> Sibyl_exchange.Deribit.parse_instrument_name name

(** Parse instrument name or return exchange-appropriate default. *)
let parse_instrument_or_default ?(exchange = Deribit) name =
  match parse_instrument_for_exchange ~exchange name with
  | Some inst -> inst
  | None ->
    (match exchange with
     | Alpaca ->
       Future
         { underlying = "AAPL"; expiry = Perpetual
         ; multiplier = 1; tick_size_cents = 1; exchange = Alpaca }
     | _ ->
       Future
         { underlying = "BTC"; expiry = Perpetual
         ; multiplier = 1; tick_size_cents = 1; exchange = Deribit })

(* ── Backtest subcommand ────────────────────── *)

let backtest_command =
  Command.basic
    ~summary:"Run backtest with synthetic or historical data"
    (let%map_open.Command config_path =
       flag "-config"
         (optional_with_default "configs/backtest_delta_hedge.toml" string)
         ~doc:"PATH TOML config file (default: configs/backtest_delta_hedge.toml)"
     in
     fun () ->
       let config = Sibyl_config.Config.load config_path in
       (* Parse instruments — dispatch on configured exchange *)
       let bt_exchange = config.exchange.exchange in
       let instruments =
         List.filter_map config.instruments ~f:(fun name ->
           match parse_instrument_for_exchange ~exchange:bt_exchange name with
           | Some inst -> Some inst
           | None ->
             eprintf "  Warning: could not parse instrument '%s'\n" name;
             None)
       in
       if List.is_empty instruments then
         eprintf "Error: No valid instruments configured\n"
       else begin
         let instrument = List.hd_exn instruments in
         (* Load or generate timeline *)
         let timeline =
           match config.backtest_data_path with
           | Some path ->
             (match Sibyl_backtesting.Data_loader.load_json path with
              | Ok tl -> tl
              | Error e -> failwith (sprintf "Failed to load backtest data: %s" e))
           | None ->
             let n = Option.value config.backtest_snapshots ~default:1000 in
             let start_price = Option.value config.backtest_start_price ~default:5000000 in
             Sibyl_backtesting.Data_loader.synthetic_timeline
               ~instrument ~n_snapshots:n
               ~start_price_cents:start_price
               ~vol_per_step:0.001
               ~spread_cents:100
         in
         printf "\n";
         printf "  Sibyl-DX Backtest\n";
         printf "  Strategy    : %s\n" config.strategy.name;
         printf "  Instruments : %s\n"
           (String.concat ~sep:", " (List.map instruments ~f:instrument_to_string));
         printf "  Timeline    : %d snapshots%s\n"
           (Array.length timeline)
           (match config.backtest_data_path with
            | Some p -> sprintf " (from %s)" p
            | None -> " (synthetic)");
         printf "\n";
         (* Build strategy factory — same dispatch logic as paper_command *)
         let bt_ex = config.exchange.exchange in
         let strategy_factory () =
           match config.strategy.name with
           | "vol_arb" ->
             let va_config =
               Option.value config.strategy.vol_arb
                 ~default:Sibyl_config.Schema.default_vol_arb
             in
             let surface_model = match va_config.surface_model with
               | "sabr" -> Sibyl_trading.Vol_arb.SABR
               | "heston" -> Sibyl_trading.Vol_arb.Heston
               | "rough_heston" -> Sibyl_trading.Vol_arb.Rough_heston
               | _ -> Sibyl_trading.Vol_arb.SVI
             in
             let va_strat_config : Sibyl_trading.Vol_arb.config =
               { entry_z = va_config.entry_z
               ; exit_z = va_config.exit_z
               ; max_lots = va_config.max_lots
               ; refit_ticks = va_config.refit_ticks
               ; instrument = parse_instrument_or_default ~exchange:bt_ex va_config.hedge_instrument
               ; rate = config.rate
               ; surface_model
               }
             in
             Sibyl_trading.Vol_arb.create_strategy
               ~config:va_strat_config ~spot_price:0.0
           | "market_maker" ->
             let mm_schema =
               Option.value config.strategy.market_maker
                 ~default:Sibyl_config.Schema.default_market_maker
             in
             let mm_config : Sibyl_trading.Market_maker.config =
               { gamma = mm_schema.gamma; sigma = mm_schema.sigma
               ; k = mm_schema.k; horizon_s = mm_schema.horizon_s
               ; max_position = mm_schema.max_position
               ; min_spread_cents = mm_schema.min_spread_cents
               ; skew_factor = mm_schema.skew_factor
               ; instrument = parse_instrument_or_default ~exchange:bt_ex mm_schema.mm_instrument
               ; refresh_threshold_pct = mm_schema.refresh_threshold_pct
               ; adverse_threshold_bps = mm_schema.adverse_threshold_bps
               ; adverse_eval_delay_s = mm_schema.adverse_eval_delay_s
               ; adverse_spread_mult = mm_schema.adverse_spread_mult
               }
             in
             Sibyl_trading.Market_maker.create_strategy ~config:mm_config ()
           | "deep_hedger" ->
             let dh2_config =
               Option.value config.strategy.deep_hedger
                 ~default:Sibyl_config.Schema.default_deep_hedger
             in
             let dh2_strat_config : Sibyl_trading.Deep_hedger.config =
               { hedge_instrument = parse_instrument_or_default ~exchange:bt_ex dh2_config.hedge_instrument
               ; max_hedge_lots = dh2_config.max_hedge_lots
               ; rate = config.rate
               ; vol_override = None
               ; weights_path = dh2_config.weights_path
               ; normalizer_path = dh2_config.normalizer_path
               ; window_size = dh2_config.window_size
               ; cost_bps = dh2_config.cost_bps
               ; fallback_tolerance = dh2_config.fallback_tolerance
               ; rebalance_interval_s = dh2_config.rebalance_interval_s
               }
             in
             Sibyl_trading.Deep_hedger.create_strategy
               ~config:dh2_strat_config ~positions:[] ~spot_price:0.0
           | _ ->
             let dh_config =
               Option.value config.strategy.delta_hedge
                 ~default:Sibyl_config.Schema.default_delta_hedge
             in
             let dh_strat_config : Sibyl_trading.Delta_hedge.config =
               { tolerance = dh_config.hedge_tolerance
               ; hedge_instrument = parse_instrument_or_default ~exchange:bt_ex dh_config.hedge_instrument
               ; max_hedge_lots = dh_config.max_hedge_lots
               ; rate = config.rate
               ; hedge_vol = Implied; delta_convention = BS_delta
               ; use_whalley_wilmott = false
               ; transaction_cost = 0.001
               ; risk_aversion = 3.0
               }
             in
             Sibyl_trading.Delta_hedge.create_strategy
               ~config:dh_strat_config ~positions:[] ~spot_price:0.0 ()
         in
         let risk_limits : Sibyl_risk.Greeks_risk.limits =
           { max_abs_delta = config.risk.max_abs_delta
           ; max_abs_gamma = config.risk.max_abs_gamma
           ; max_abs_vega = config.risk.max_abs_vega
           ; max_concentration = config.risk.max_concentration
           }
         in
         let ks_config : Sibyl_risk.Kill_switch.config =
           { max_daily_loss_pct = config.risk.max_daily_loss_pct
           ; max_drawdown_pct = config.risk.max_drawdown_pct
           ; max_consecutive_errors = config.risk.max_consecutive_errors
           }
         in
         let engine_config : Sibyl_backtesting.Engine.config =
           { timeline
           ; instruments
           ; strategy_factory
           ; initial_equity_cents = config.risk.initial_balance_cents
           ; risk_limits
           ; kill_switch_config = ks_config
           ; position_limits = Some
               { max_position_pct = config.risk.max_position_pct
               ; max_exposure_pct = config.risk.max_exposure_pct
               ; max_underlying_pct = config.risk.max_underlying_pct
               ; min_margin_reserve_pct = config.risk.min_margin_reserve_pct
               }
           ; rate = config.rate
           }
         in
         let result = Sibyl_backtesting.Engine.run engine_config in
         printf "  %s\n\n" (Sibyl_backtesting.Result.summary_string result);
         (* Write JSON output if configured *)
         match config.backtest_output_path with
         | Some path ->
           let json = Sibyl_backtesting.Result.to_json result in
           Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json ^ "\n");
           printf "  Full results written to %s\n\n" path
         | None -> ()
       end)

(* ── Shared trading context ─────────────────── *)

(** Record holding all runtime objects needed by both paper and live commands.
    Built synchronously from config + initial positions/equity. *)
type trading_context =
  { config : Sibyl_config.Schema.t
  ; instruments : instrument list
  ; strategy : Sibyl_trading.Strategy_intf.strategy
  ; interval : Time_float.Span.t
  ; kill_switch : Sibyl_risk.Kill_switch.t
  ; risk_limits : Sibyl_risk.Greeks_risk.limits
  ; bridge : Sibyl_ipc.Bridge.t
  ; position_limits : Sibyl_risk.Position_limits.config
  ; logger : Sibyl_trading.Log.t
  ; order_tracker : Sibyl_trading.Order_tracker.t
  ; slippage : Sibyl_trading.Slippage.t
  ; margin_cache : Sibyl_trading.Margin_cache.t
  ; checkpoint_path : string
  ; preflight : bool
  ; vpin : Sibyl_risk.Vpin.t option
  ; execution_config : Sibyl_trading.Almgren_chriss.config option
  ; kyle_lambda : Sibyl_trading.Kyle_lambda.t option
  ; propagator : Sibyl_trading.Propagator.t option
  ; feed_metrics : Sibyl_trading.Feed_metrics.t option
  ; exec_algorithm : Sibyl_trading.Trader.exec_algorithm option
  ; liquidity_config : Sibyl_risk.Liquidity_gate.config option
  ; data_quality_gate : Sibyl_risk.Data_quality_gate.t option
  ; cvar_gate : Sibyl_risk.Cvar_gate.t option
  ; flash_crash : Sibyl_risk.Flash_crash.t option
  ; vol_regime : Sibyl_trading.Vol_regime.t option
  ; regime_max_stale_s : float option
  ; margin_gate_config : Sibyl_risk.Margin_gate.config option
  ; signal_consumer : Sibyl_trading.Signal_consumer.t option
  ; reconciliation_config : Sibyl_config.Schema.reconciliation_config option
  ; pnl_tracker : Sibyl_trading.Pnl_tracker.t
  ; primary_underlying : string option
    (** Underlying for the daily P&L-attribution publish (roadmap D4); the first
        Option/Future's underlying, or None for a Binary-only / empty book. *)
  }

(** Build a trading context from config, positions, and initial equity.
    Synchronous — all gate/strategy/risk construction is pure computation. *)
let build_trading_context
    ~config_path
    ?checkpoint_override
    ~(positions : Sibyl_contract.Instrument.position list)
    ~(initial_equity_cents : int)
    ~preflight ()
  =
  let config = Sibyl_config.Config.load config_path in
  let checkpoint_path =
    Option.value checkpoint_override ~default:config.checkpoint_path
  in
  (* Logger *)
  let logger =
    Sibyl_trading.Log.create
      ~min_level:(Sibyl_trading.Log.level_of_string config.log_level)
      ?path:config.log_path ()
  in
  (* Parse instruments — dispatch on configured exchange *)
  let exchange = config.exchange.exchange in
  let instruments =
    List.filter_map config.instruments ~f:(fun name ->
      match parse_instrument_for_exchange ~exchange name with
      | Some inst -> Some inst
      | None ->
        eprintf "  Warning: could not parse instrument '%s'\n" name;
        None)
  in
  (* ADR-002 strategy allowlist: only csp runs in production mode (Festina
     overlay). Any other strategy requires an explicit operator override via
     SIBYL_ADR002_OVERRIDE=<reason> — the reason is logged, not validated.
     Rationale: several options strategies (iron_condor, covered_call, vrp)
     declare conviction gates that previously received a vacuous 0.5 (fixed
     2026-04-23), so they can trade autonomously if registered. Fail-closed
     at startup rather than hope the per-strategy gates are all sound.

     W6 (2026-05-21): covered_call shadow soak. SIBYL_ADR002_SHADOW=true
     adds covered_call to the allowlist without unlocking other strategies
     and without the OVERRIDE big-hammer. A 4-week paper soak (per
     inherited-raven W6) verifies IC > 0, assignment rate < 25%, and
     max single-position loss < 1.5x avg theta before promoting to live. *)
  let () =
    let name = config.strategy.name in
    let shadow_enabled =
      match Sys.getenv "SIBYL_ADR002_SHADOW" with
      | Some v ->
        (match String.lowercase v with
         | "true" | "1" | "yes" -> true
         | _ -> false)
      | None -> false
    in
    let adr002_allowed =
      let base = [ "csp"; "cash_secured_put"; "delta_hedge"; "deep_hedger" ] in
      let with_shadow =
        if shadow_enabled then "covered_call" :: base else base
      in
      List.mem ~equal:String.equal with_shadow name
    in
    if not adr002_allowed then begin
      match Sys.getenv "SIBYL_ADR002_OVERRIDE" with
      | Some reason when String.length reason > 0 ->
        eprintf "[adr002] Strategy %s: operator override engaged (reason=%s)\n%!"
          name reason
      | _ ->
        eprintf "[adr002] Strategy %s is NOT on the ADR-002 production \
                 allowlist. For covered_call shadow soak, set \
                 SIBYL_ADR002_SHADOW=true. For other strategies, set \
                 SIBYL_ADR002_OVERRIDE=<reason> to force a run. See \
                 docs/adr/002-festina-operating-discipline.md.\n%!" name;
        exit 1
    end
    else if String.equal name "covered_call" && shadow_enabled then
      eprintf "[adr002] Strategy covered_call: shadow soak engaged (W6, \
               4-week paper before promotion to live)\n%!"
  in
  (* Strategy dispatch *)
  let strategy, interval =
    match config.strategy.name with
    | "vol_arb" ->
      let va_config =
        Option.value config.strategy.vol_arb
          ~default:Sibyl_config.Schema.default_vol_arb
      in
      let surface_model = match va_config.surface_model with
        | "sabr" -> Sibyl_trading.Vol_arb.SABR
        | "heston" -> Sibyl_trading.Vol_arb.Heston
        | "rough_heston" -> Sibyl_trading.Vol_arb.Rough_heston
        | _ -> Sibyl_trading.Vol_arb.SVI
      in
      let va_strat_config : Sibyl_trading.Vol_arb.config =
        { entry_z = va_config.entry_z
        ; exit_z = va_config.exit_z
        ; max_lots = va_config.max_lots
        ; refit_ticks = va_config.refit_ticks
        ; instrument = parse_instrument_or_default ~exchange va_config.hedge_instrument
        ; rate = config.rate
        ; surface_model
        }
      in
      let strat =
        Sibyl_trading.Vol_arb.create_strategy
          ~config:va_strat_config ~spot_price:0.0
      in
      (strat, Time_float.Span.of_sec 5.0)
    | "market_maker" ->
      let mm_schema =
        Option.value config.strategy.market_maker
          ~default:Sibyl_config.Schema.default_market_maker
      in
      let mm_config : Sibyl_trading.Market_maker.config =
        { gamma = mm_schema.gamma
        ; sigma = mm_schema.sigma
        ; k = mm_schema.k
        ; horizon_s = mm_schema.horizon_s
        ; max_position = mm_schema.max_position
        ; min_spread_cents = mm_schema.min_spread_cents
        ; skew_factor = mm_schema.skew_factor
        ; instrument = parse_instrument_or_default ~exchange mm_schema.mm_instrument
        ; refresh_threshold_pct = mm_schema.refresh_threshold_pct
        ; adverse_threshold_bps = mm_schema.adverse_threshold_bps
        ; adverse_eval_delay_s = mm_schema.adverse_eval_delay_s
        ; adverse_spread_mult = mm_schema.adverse_spread_mult
        }
      in
      let pin_model = match config.pin_model with
        | None -> None
        | Some pc ->
          Some (Sibyl_risk.Pin_model.create
            ~config:{ window = pc.window
                    ; bucket_size = pc.bucket_size
                    ; pin_threshold = pc.pin_threshold
                    ; min_observations = pc.min_observations } ())
      in
      let strat =
        Sibyl_trading.Market_maker.create_strategy
          ~config:mm_config ?pin_model ()
      in
      (strat, Time_float.Span.of_sec 1.0)
    | "deep_hedger" ->
      let dh2_config =
        Option.value config.strategy.deep_hedger
          ~default:Sibyl_config.Schema.default_deep_hedger
      in
      let dh2_strat_config : Sibyl_trading.Deep_hedger.config =
        { hedge_instrument = parse_instrument_or_default ~exchange dh2_config.hedge_instrument
        ; max_hedge_lots = dh2_config.max_hedge_lots
        ; rate = config.rate
        ; vol_override = None
        ; weights_path = dh2_config.weights_path
        ; normalizer_path = dh2_config.normalizer_path
        ; window_size = dh2_config.window_size
        ; cost_bps = dh2_config.cost_bps
        ; fallback_tolerance = dh2_config.fallback_tolerance
        ; rebalance_interval_s = dh2_config.rebalance_interval_s
        }
      in
      let strat =
        Sibyl_trading.Deep_hedger.create_strategy
          ~config:dh2_strat_config ~positions ~spot_price:0.0
      in
      (strat, Time_float.Span.of_sec dh2_config.rebalance_interval_s)
    | "options_composite" ->
      (* Full composite: 7 strategies with independent position limits *)
      let bridge = Sibyl_ipc.Bridge.create () in
      let strategies = [
        (* Income: theta-positive *)
        Sibyl_trading.Csp_strategy.create_strategy
          ~config:
            (Sibyl_trading.Csp_strategy.config_of_schema config
               { Sibyl_trading.Csp_strategy.default_config with max_positions = 3 })
          ~logger ~bridge ();
        Sibyl_trading.Iron_condor_strategy.create_strategy
          ~config:{ Sibyl_trading.Iron_condor_strategy.default_config with max_positions = 2 } ~bridge ();
        Sibyl_trading.Vrp_strategy.create_strategy
          ~config:{ Sibyl_trading.Vrp_strategy.default_config with max_positions = 2 } ~bridge ();
        Sibyl_trading.Butterfly_strategy.create_strategy
          ~config:Sibyl_trading.Butterfly_strategy.default_config ~bridge ();
        Sibyl_trading.Calendar_spread_strategy.create_strategy
          ~config:Sibyl_trading.Calendar_spread_strategy.default_config ~bridge ();
        (* Vol: gamma-positive *)
        Sibyl_trading.Earnings_straddle_strategy.create_strategy
          ~config:{ Sibyl_trading.Earnings_straddle_strategy.default_config with max_positions = 3 } ~bridge ();
        Sibyl_trading.Gamma_scalp_strategy.create_strategy
          ~config:{ Sibyl_trading.Gamma_scalp_strategy.default_config with max_positions = 2 } ~bridge ();
      ] in
      let coord_limits = Sibyl_trading.Portfolio_greeks_coordinator.default_limits in
      (* Track cycle-of-last-hedge to avoid ping-pong if hedge hasn't filled yet *)
      let last_hedge_cycle = ref 0 in
      let tick_counter = ref 0 in
      (* ADR-012: optionally delegate the composite's delta-hedge leg to the
         learned Deep_hedger (SPY). OFF by default — the env flag keeps the
         analytical Portfolio_greeks_coordinator hedge as the baseline, so the
         default composite is unchanged. The Deep_hedger itself falls back to
         analytical when no SPY weights are promoted. *)
      let use_deep_hedge =
        match Sys.getenv "SIBYL_COMPOSITE_DEEP_HEDGE" with
        | Some v ->
          (match String.lowercase v with "true" | "1" | "yes" -> true | _ -> false)
        | None -> false
      in
      let deep_hedge_strat =
        if not use_deep_hedge then None
        else begin
          let spy_inst = Sibyl_contract.Instrument.Future
            { underlying = "SPY"; expiry = Perpetual; multiplier = 1
            ; tick_size_cents = 1; exchange = Alpaca } in
          let dh_cfg : Sibyl_trading.Deep_hedger.config =
            { hedge_instrument = spy_inst
            ; max_hedge_lots = 50
            ; rate = 0.05
            ; vol_override = None
            ; weights_path = "models/deep_hedge/SPY/hedge_weights.json"
            ; normalizer_path = "models/deep_hedge/SPY/hedge_normalizer.json"
            ; window_size = 10
            ; cost_bps = 2.0
            ; fallback_tolerance = 1.0
            ; rebalance_interval_s = 60.0
            } in
          Some (Sibyl_trading.Deep_hedger.create_strategy
                  ~config:dh_cfg ~positions:[] ~spot_price:0.0)
        end
      in
      let strat : Sibyl_trading.Strategy_intf.strategy =
        { name = "options_composite"
        ; on_tick = (fun orderbooks regime ->
            incr tick_counter;
            let raw_signals =
              List.concat_map strategies ~f:(fun s -> s.on_tick orderbooks regime)
            in
            (* Aggregate current book for gate testing *)
            let book =
              Sibyl_trading.Portfolio_greeks_coordinator.aggregate strategies
            in
            (* Use first orderbook's mid as spot estimate; fallback to $100 *)
            let spot = match orderbooks with
              | ob :: _ ->
                (match ob.bids, ob.asks with
                 | b :: _, a :: _ -> Float.of_int (b.price_cents + a.price_cents) /. 200.0
                 | _ -> 100.0)
              | [] -> 100.0
            in
            let vol = match regime with
              | Some rs -> Float.max 0.10 rs.Sibyl_trading.Regime.realized_vol
              | None -> 0.30
            in
            let approved, blocked_n, reasons =
              Sibyl_trading.Portfolio_greeks_coordinator.filter_signals
                ~book ~limits:coord_limits ~spot ~vol ~rate:0.05 raw_signals
            in
            if blocked_n > 0 then
              eprintf "[greeks_gate] blocked %d signals: %s\n%!"
                blocked_n (String.concat ~sep:"; " (List.take reasons 3));
            (* Auto-hedge: emit a delta-flattening order when book delta exceeds
               threshold. Use SPY as the hedge instrument. Dedup by 5-tick
               cooldown (hedges take a cycle or two to fill). *)
            let hedge_sigs =
              if !tick_counter - !last_hedge_cycle < 5 then []
              else match deep_hedge_strat with
              | Some dh ->
                (* Learned hedge leg: the Deep_hedger consumes the SPY orderbook
                   and the fills routed to it (see on_fill) and emits the hedge
                   order, internally NN-or-analytical. *)
                let sigs = dh.on_tick orderbooks regime in
                if not (List.is_empty sigs) then begin
                  last_hedge_cycle := !tick_counter;
                  List.iter sigs ~f:(fun s ->
                    eprintf "[auto_hedge_nn] %s\n%!" s.Sibyl_trading.Strategy_intf.reason)
                end;
                sigs
              | None -> begin
                let spy_inst = Sibyl_contract.Instrument.Future {
                  underlying = "SPY";
                  expiry = Perpetual;
                  multiplier = 1;
                  tick_size_cents = 1;
                  exchange = Alpaca;
                } in
                let spy_price_cents = Float.to_int (spot *. 100.0) in
                match Sibyl_trading.Portfolio_greeks_coordinator.delta_hedge_signal
                        ~book ~limits:coord_limits
                        ~hedge_instrument:spy_inst
                        ~hedge_price_cents:spy_price_cents with
                | None -> []
                | Some sig_ ->
                  last_hedge_cycle := !tick_counter;
                  eprintf "[auto_hedge] %s\n%!" sig_.reason;
                  [sig_]
              end
            in
            approved @ hedge_sigs)
        ; on_fill = (fun fill ->
            List.iter strategies ~f:(fun s -> s.on_fill fill);
            (* Route fills to the learned hedge leg so it tracks the aggregate
               book delta. Excluded from portfolio_greeks below to avoid
               double-counting (it rebuilds the book from these same fills). *)
            Option.iter deep_hedge_strat ~f:(fun dh -> dh.on_fill fill))
        ; portfolio_greeks = (fun () ->
            List.fold strategies ~init:Sibyl_contract.Greeks.zero ~f:(fun acc s ->
              Sibyl_contract.Greeks.add acc (s.portfolio_greeks ())))
        ; get_vol_arb_status = None
        }
      in
      (strat, Time_float.Span.of_sec 60.0)
    | "covered_call" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Covered_call_strategy.create_strategy
          ~config:Sibyl_trading.Covered_call_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 60.0)  (* 60s tick — options are slow *)
    | "csp" | "cash_secured_put" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let csp_config =
        Sibyl_trading.Csp_strategy.config_of_schema config
          Sibyl_trading.Csp_strategy.default_config
      in
      Sibyl_trading.Csp_strategy.log_config logger csp_config;
      let strat =
        Sibyl_trading.Csp_strategy.create_strategy
          ~config:csp_config ~logger ~bridge ()
      in
      (strat, Time_float.Span.of_sec 60.0)
    | "iron_condor" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Iron_condor_strategy.create_strategy
          ~config:Sibyl_trading.Iron_condor_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 60.0)
    | "vrp" | "vrp_harvest" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Vrp_strategy.create_strategy
          ~config:Sibyl_trading.Vrp_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 60.0)
    | "protective_put" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Protective_put_strategy.create_strategy
          ~config:Sibyl_trading.Protective_put_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 60.0)
    | "earnings_straddle" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Earnings_straddle_strategy.create_strategy
          ~config:Sibyl_trading.Earnings_straddle_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 300.0)  (* 5 min — earnings are slow *)
    | "calendar_spread" | "calendar" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Calendar_spread_strategy.create_strategy
          ~config:Sibyl_trading.Calendar_spread_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 60.0)
    | "butterfly" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Butterfly_strategy.create_strategy
          ~config:Sibyl_trading.Butterfly_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 60.0)
    | "dispersion" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Dispersion_strategy.create_strategy
          ~config:Sibyl_trading.Dispersion_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 300.0)  (* 5 min — rebalance is slow *)
    | "ratio_spread" | "ratio" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Ratio_spread_strategy.create_strategy
          ~config:Sibyl_trading.Ratio_spread_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 60.0)
    | "collar" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Collar_strategy.create_strategy
          ~config:Sibyl_trading.Collar_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 60.0)
    | "gamma_scalp" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Gamma_scalp_strategy.create_strategy
          ~config:Sibyl_trading.Gamma_scalp_strategy.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 60.0)
    | "edge_harvester" ->
      let eh_config =
        Option.value config.strategy.edge_harvester
          ~default:Sibyl_config.Schema.default_edge_harvester
      in
      let bridge = Sibyl_ipc.Bridge.create () in
      let eh_strat_config : Sibyl_trading.Edge_harvester.config =
        { min_net_edge_cents = eh_config.min_net_edge_cents
        ; max_simultaneous_positions = eh_config.max_simultaneous_positions
        ; max_position_per_contract = eh_config.max_position_per_contract
        ; kelly_fraction_cap = eh_config.kelly_fraction_cap
        ; bankroll_cents = eh_config.bankroll_cents
        ; exit_edge_cents = eh_config.exit_edge_cents
        ; scan_stale_seconds = eh_config.scan_stale_seconds
        }
      in
      let strat =
        Sibyl_trading.Edge_harvester.create_strategy
          ~config:eh_strat_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 5.0)  (* 5s tick interval *)
    | "copy_trader" ->
      let bridge = Sibyl_ipc.Bridge.create () in
      let strat =
        Sibyl_trading.Copy_trader.create_strategy
          ~config:Sibyl_trading.Copy_trader.default_config ~bridge ()
      in
      (strat, Time_float.Span.of_sec 1.0)  (* 1s tick — copy trader is latency-sensitive *)
    | name ->
      if not (String.equal name "delta_hedge") then
        eprintf "  Warning: unknown strategy '%s', defaulting to delta_hedge\n" name;
      let dh_config =
        Option.value config.strategy.delta_hedge
          ~default:Sibyl_config.Schema.default_delta_hedge
      in
      let dh_strat_config : Sibyl_trading.Delta_hedge.config =
        { tolerance = dh_config.hedge_tolerance
        ; hedge_instrument = parse_instrument_or_default ~exchange dh_config.hedge_instrument
        ; max_hedge_lots = dh_config.max_hedge_lots
        ; rate = config.rate
        ; hedge_vol = Implied; delta_convention = BS_delta
        ; use_whalley_wilmott = false
        ; transaction_cost = 0.001
        ; risk_aversion = 3.0
        }
      in
      let strat =
        Sibyl_trading.Delta_hedge.create_strategy
          ~config:dh_strat_config ~positions ~spot_price:0.0 ()
      in
      (strat, Time_float.Span.of_sec dh_config.rebalance_interval_s)
  in
  (* Risk *)
  let risk_limits : Sibyl_risk.Greeks_risk.limits =
    { max_abs_delta = config.risk.max_abs_delta
    ; max_abs_gamma = config.risk.max_abs_gamma
    ; max_abs_vega = config.risk.max_abs_vega
    ; max_concentration = config.risk.max_concentration
    }
  in
  let ks_config : Sibyl_risk.Kill_switch.config =
    { max_daily_loss_pct = config.risk.max_daily_loss_pct
    ; max_drawdown_pct = config.risk.max_drawdown_pct
    ; max_consecutive_errors = config.risk.max_consecutive_errors
    }
  in
  let kill_switch =
    (* The declared calendar is resolved by [Civil.of_declared], in the library,
       and handed straight to the constructor. No local binding sits between the
       resolution and its use, so there is nothing for a later rebinding to
       shadow -- panel round 2 (Kimi re-run) showed that a one-line rebinding of
       the resolved value to [Internal_utc], placed after an inlined resolution,
       kept every textual pin green while seating every dx book on UTC.
       test_civil_day.ml asserts this file binds no such local, so do not
       introduce one here -- not even in a comment.

       A typo in [risk.day_basis] raises inside [of_declared] and stops the book
       at startup rather than quietly seating it on a default calendar; an EMPTY
       declaration starts the book on UTC and says so on stderr, because UTC rolls
       the daily-loss budget at 20:00 America/New_York and a book running the
       wrong day looks completely healthy. Both behaviours are pinned in
       test_civil_day.ml against the function, not against this text. *)
    Sibyl_risk.Kill_switch.create
      ~initial_equity_cents
      ~config:ks_config
      ~basis:(Sibyl_risk.Civil.of_declared config.risk.day_basis)
      ()
  in
  let bridge = Sibyl_ipc.Bridge.create () in
  let position_limits : Sibyl_risk.Position_limits.config =
    { max_position_pct = config.risk.max_position_pct
    ; max_exposure_pct = config.risk.max_exposure_pct
    ; max_underlying_pct = config.risk.max_underlying_pct
    ; min_margin_reserve_pct = config.risk.min_margin_reserve_pct
    }
  in
  (* Optional gates *)
  let vpin = match config.vpin with
    | None -> None
    | Some vc ->
      let vpin_config : Sibyl_risk.Vpin.config =
        { bucket_volume = vc.bucket_volume
        ; n_buckets = vc.n_buckets
        ; toxicity_threshold = vc.toxicity_threshold
        ; scale_threshold = vc.scale_threshold
        ; min_scale = vc.min_scale
        }
      in
      Some (Sibyl_risk.Vpin.create ~config:vpin_config ())
  in
  let execution_config = match config.execution with
    | None -> None
    | Some ec ->
      Some (Sibyl_trading.Almgren_chriss.{
        risk_aversion = ec.risk_aversion
      ; temporary_impact = ec.temporary_impact
      ; permanent_impact = ec.permanent_impact
      ; volatility = ec.volatility
      ; n_steps = ec.n_steps
      ; slice_threshold = ec.slice_threshold
      })
  in
  let kyle_lambda = match config.kyle_lambda with
    | None -> None
    | Some klc ->
      Some (Sibyl_trading.Kyle_lambda.create
        ~config:{ window = klc.window
                ; min_observations = klc.min_observations
                ; regularization = klc.regularization } ())
  in
  let propagator = match config.propagator with
    | None -> None
    | Some pc ->
      Some (Sibyl_trading.Propagator.create
        ~config:{ eta = pc.eta; delta = pc.delta; gamma = pc.gamma
                ; min_calibration_fills = pc.min_calibration_fills
                ; recalibrate_interval = pc.recalibrate_interval
                ; regularization = 1e-6 } ())
  in
  let feed_metrics = match config.feed_metrics with
    | None -> None
    | Some fmc ->
      Some (Sibyl_trading.Feed_metrics.create
        ~config:{ window = fmc.window
                ; report_interval = fmc.report_interval } ())
  in
  let exec_algorithm = match config.execution with
    | None -> None
    | Some ec ->
      (match ec.algorithm with
       | "twap" -> Some (Sibyl_trading.Trader.TWAP ec.n_steps)
       | "vwap" -> Some (Sibyl_trading.Trader.VWAP_uniform ec.n_steps)
       | _ -> Some Sibyl_trading.Trader.AC)
  in
  let order_tracker =
    Sibyl_trading.Order_tracker.create
      ~config:{ stale_threshold_s = config.stale_order_threshold_s
              ; max_tracked = 500 } ()
  in
  let slippage = Sibyl_trading.Slippage.create () in
  let initial_balance =
    { available_cents = initial_equity_cents
    ; total_equity_cents = initial_equity_cents
    ; margin_used_cents = 0
    ; currency = BTC }
  in
  let margin_cache =
    Sibyl_trading.Margin_cache.create
      ~initial_balance ~ttl_s:config.margin_cache_ttl_s ()
  in
  let liquidity_config = Option.map config.liquidity ~f:(fun lc ->
    Sibyl_risk.Liquidity_gate.{ max_spread_pct = lc.max_spread_pct
    ; min_depth_contracts = lc.min_depth_contracts
    ; scale_threshold_pct = lc.scale_threshold_pct
    ; min_scale = lc.min_scale; enforce = lc.enforce }) in
  let data_quality_gate = Option.map config.data_quality ~f:(fun dq ->
    Sibyl_risk.Data_quality_gate.create
      { max_signal_age_s = dq.max_signal_age_s
      ; max_orderbook_age_s = dq.max_orderbook_age_s
      ; max_price_change_pct = dq.max_price_change_pct
      ; enforce = dq.enforce }) in
  let cvar_gate = Option.map config.cvar ~f:(fun cv ->
    Sibyl_risk.Cvar_gate.create
      { confidence = cv.confidence; threshold_quantile = cv.threshold_quantile
      ; min_observations = cv.min_observations
      ; elevated_cvar_cents = cv.elevated_cvar_cents
      ; extreme_cvar_cents = cv.extreme_cvar_cents
      ; window_days = cv.window_days; refit_interval = cv.refit_interval
      ; equity_cents = cv.equity_cents }) in
  let flash_crash = Option.bind config.flash_crash ~f:(fun fc ->
    if fc.enabled then
      Some (Sibyl_risk.Flash_crash.create
        { cusum_threshold = fc.cusum_threshold
        ; cusum_drift = fc.cusum_drift
        ; vpin_threshold = fc.vpin_threshold
        ; spread_multiplier = fc.spread_multiplier
        ; cooldown_s = fc.cooldown_s
        ; spread_baseline_window = fc.spread_baseline_window
        })
    else None) in
  let vol_regime =
    Option.bind config.regime ~f:(fun rc ->
      if rc.enabled then
        Some (Sibyl_trading.Vol_regime.create
          ~short_window:rc.vol_short_window
          ~long_window:rc.vol_long_window ())
      else None)
  in
  let regime_max_stale_s =
    Option.map config.regime ~f:(fun rc -> rc.max_stale_s)
  in
  let margin_gate_config = Option.bind config.margin_gate ~f:(fun mg ->
    if mg.enabled then
      Some Sibyl_risk.Margin_gate.{ warn_threshold = mg.warn_threshold
      ; block_threshold = mg.block_threshold
      ; min_scale = mg.min_scale
      ; enabled = mg.enabled }
    else None) in
  let signal_consumer = Option.bind config.signal_consumer ~f:(fun sc ->
    if sc.enabled then
      Some (Sibyl_trading.Signal_consumer.create bridge
        ~default_quantity:sc.default_quantity
        ~max_quantity:sc.max_quantity)
    else None) in
  let reconciliation_config = config.reconciliation in
  let pnl_tracker =
    Sibyl_trading.Pnl_tracker.create
      ~initial_equity_cents:initial_equity_cents ()
  in
  let primary_underlying =
    (* roadmap D4: the book's underlying for the daily P&L-attribution publish.
       Single-underlying books only; Binary (prediction-market) instruments have
       no single spot, so they yield None and the publish stays dormant. *)
    List.find_map instruments ~f:(function
      | Option { underlying; _ } | Future { underlying; _ } -> Some underlying
      | Binary _ -> None)
  in
  { config; instruments; strategy; interval; kill_switch; risk_limits
  ; bridge; position_limits; logger; order_tracker; slippage; margin_cache
  ; checkpoint_path; preflight; vpin; execution_config; kyle_lambda
  ; propagator; feed_metrics; exec_algorithm; liquidity_config
  ; data_quality_gate; cvar_gate; flash_crash; vol_regime; regime_max_stale_s
  ; margin_gate_config; signal_consumer; reconciliation_config
  ; pnl_tracker; primary_underlying
  }

(* ── Paper subcommand (async — delta hedge with live data) ── *)

let paper_command =
  Async.Command.async_or_error
    ~summary:"Run paper trading session with live market data and delta hedging"
    (let%map_open.Command config_path =
       flag "-config"
         (optional_with_default "configs/paper_delta_hedge.toml" string)
         ~doc:"PATH TOML config file (default: configs/paper_delta_hedge.toml)"
     and checkpoint_override =
       flag "-checkpoint" (optional string)
         ~doc:"PATH Override checkpoint path from config"
     and preflight =
       flag "-preflight" no_arg
         ~doc:" Run connectivity checks before trading"
     in
     fun () ->
       let open Async in
       (* Connect paper client *)
       let%bind paper_result = Sibyl_exchange.Paper.connect () in
       match paper_result with
       | Error e -> return (Error (Error.of_string e))
       | Ok paper_conn ->
         (* Load config for initial balance *)
         let config = Sibyl_config.Config.load config_path in
         (* Set initial balance from config *)
         paper_conn.balance <-
           { paper_conn.balance with
             available_cents = config.risk.initial_balance_cents
           ; total_equity_cents = config.risk.initial_balance_cents
           };
         (* Get current positions *)
         let%bind pos_result = Sibyl_exchange.Paper.get_positions paper_conn in
         let positions = match pos_result with Ok p -> p | Error _ -> [] in
         (* Build shared trading context *)
         let ctx =
           build_trading_context ~config_path ?checkpoint_override
             ~positions ~initial_equity_cents:config.risk.initial_balance_cents
             ~preflight ()
         in
         if List.is_empty ctx.instruments
         then return (Error (Error.of_string "No valid instruments configured"))
         else (
           Core.printf "\n";
           Core.printf "  Sibyl-DX Paper Trading v0.3.0\n";
           Core.printf "  Strategy    : %s\n" ctx.config.strategy.name;
           Core.printf "  Instruments : %s\n"
             (String.concat ~sep:", " (List.map ctx.instruments ~f:instrument_to_string));
           Core.printf "  Checkpoint  : %s\n" ctx.checkpoint_path;
           Core.printf "  Log level   : %s\n" ctx.config.log_level;
           Core.printf "\n";
           (* Restore checkpoint if exists *)
           let initial_cycle, initial_orders =
             match Sibyl_trading.Checkpoint.load ~path:ctx.checkpoint_path with
             | Ok (Some ckpt) ->
               Core.printf "  Restoring checkpoint from %s\n" ckpt.saved_at;
               Core.printf "  Restored %d positions, cycle %d\n"
                 (List.length ckpt.positions) ckpt.cycle_count;
               Sibyl_trading.Checkpoint.restore_to_paper paper_conn ckpt;
               Option.iter ckpt.kill_switch_state ~f:(fun ks_json ->
                 Sibyl_risk.Kill_switch.restore_state ctx.kill_switch ks_json;
                 Core.printf "  Restored kill switch state\n");
               Option.iter ckpt.pnl_tracker_state ~f:(fun pt_json ->
                 Sibyl_trading.Pnl_tracker.restore ctx.pnl_tracker pt_json;
                 Core.printf "  Restored PnL tracker state\n");
               Option.iter ckpt.order_tracker_state ~f:(fun ot_json ->
                 Sibyl_trading.Order_tracker.restore ctx.order_tracker ot_json;
                 Core.printf "  Restored order tracker state\n");
               (* Zombie guard: auto-reset kill switch from graceful-shutdown checkpoint *)
               if Sibyl_risk.Kill_switch.is_killed ctx.kill_switch then begin
                 Core.printf "  WARNING: checkpoint was killed (%s)\n"
                   (Option.value (Sibyl_risk.Kill_switch.reason ctx.kill_switch)
                      ~default:"unknown");
                 Core.printf "  Resetting kill switch for fresh session.\n";
                 Sibyl_risk.Kill_switch.reset ctx.kill_switch
               end;
               (* Clear stale halt.json from prior graceful shutdown *)
               (match Sibyl_ipc.Bridge.clear_halt ctx.bridge with
                | Ok () -> Core.printf "  Cleared stale halt sentinel\n"
                | Error _ -> ());
               (ckpt.cycle_count, ckpt.total_orders)
             | Ok None ->
               Core.printf "  No checkpoint found — starting fresh\n";
               (0, 0)
             | Error e ->
               Core.printf "  Warning: checkpoint load failed: %s\n" e;
               (0, 0)
           in
           (* Create trader *)
           let module PaperTrader = Sibyl_trading.Trader.Make(Sibyl_exchange.Paper) in
           let trader_state = PaperTrader.create_state paper_conn in
           trader_state.cycle_count <- initial_cycle;
           trader_state.total_orders <- initial_orders;
           (* Signal handlers: SIGTERM/SIGINT → graceful shutdown *)
           Async.Signal.handle [ Signal.term; Signal.int ] ~f:(fun signal ->
             Core.eprintf "Received %s, shutting down...\n"
               (Signal.to_string signal);
             Sibyl_trading.Log.log_event ctx.logger ~level:Warn
               ~event:"signal_received"
               ~fields:[ "signal", `String (Signal.to_string signal) ];
             trader_state.running <- false);
           (* SIGUSR1 → status dump *)
           Async.Signal.handle [ Signal.usr1 ] ~f:(fun _signal ->
             Sibyl_trading.Log.log_event ctx.logger ~level:Info
               ~event:"status_dump"
               ~fields:[ "cycle", `Int trader_state.cycle_count
                       ; "total_orders", `Int trader_state.total_orders ]);
           (* Log startup *)
           Sibyl_trading.Log.log_startup ctx.logger
             ~instruments:(List.map ctx.instruments ~f:instrument_to_string)
             ~strategy:ctx.config.strategy.name
             ~paper_mode:ctx.config.exchange.paper_mode;
           (* Try to connect live feed *)
           let%bind live_feed_opt =
             let%bind feed_result =
               Sibyl_trading.Live_feed.create ~paper:paper_conn
             in
             match feed_result with
             | Ok feed ->
               Core.printf "  Live feed   : connected to Deribit %s\n"
                 (if ctx.config.exchange.testnet then "testnet" else "production");
               let%bind () = Sibyl_trading.Live_feed.subscribe feed ~instruments:ctx.instruments in
               Core.printf "  Subscribed  : %d instruments\n"
                 (List.length ctx.instruments);
               return (Some feed)
             | Error e ->
               Core.printf "  Live feed   : offline (%s)\n" e;
               Core.printf "  Running in paper-only mode (no live data)\n";
               return None
           in
           let%bind bal = Sibyl_exchange.Paper.get_balance paper_conn in
           (match bal with
            | Ok b ->
              Core.printf "  Balance     : $%d.%02d\n"
                (b.available_cents / 100) (b.available_cents mod 100)
            | Error _ -> ());
           Core.printf "\n  Paper trading active. Press Ctrl-C to exit.\n\n";
           let coord_bridge = Sibyl_ipc.Bridge.create () in
           let on_cycle (result : Sibyl_trading.Trader.cycle_result) =
             let greeks = ctx.strategy.portfolio_greeks () in
             (* Publish book-level Greeks to IPC every cycle for dashboard. *)
             let%bind paper_pos_result = Sibyl_exchange.Paper.get_positions paper_conn in
             let paper_positions =
               match paper_pos_result with Ok p -> p | Error _ -> [] in
             let n_opts_p = List.count paper_positions ~f:(fun p ->
               match p.instrument with Option _ -> true | _ -> false) in
             let n_eq_p = List.length paper_positions - n_opts_p in
             let book : Sibyl_trading.Portfolio_greeks_coordinator.book =
               { total = greeks
               ; per_strategy = [ { name = ctx.strategy.name; greeks } ]
               ; n_options_positions = n_opts_p
               ; n_equity_positions = n_eq_p
               }
             in
             Sibyl_trading.Portfolio_greeks_coordinator.write_ipc
               ~bridge:coord_bridge ~book;
             Sibyl_trading.Log.log_cycle ctx.logger
               ~cycle:trader_state.cycle_count
               ~signals:result.signals_generated
               ~orders:result.orders_placed
               ~errors:result.errors
               ~net_delta:greeks.delta;
             (* Detect auth failure → trip kill switch *)
             List.iter result.errors ~f:(fun e ->
               match Sibyl_exchange.Exchange_error.parse_tag e with
               | Some Sibyl_exchange.Exchange_error.Auth_failed ->
                 Sibyl_risk.Kill_switch.trip ctx.kill_switch ~reason:e
               | _ -> ());
             (* Mark-to-market before reading positions *)
             Sibyl_exchange.Paper.update_unrealized_pnl paper_conn;
             let%bind pos_result = Sibyl_exchange.Paper.get_positions paper_conn in
             let unrealized = match pos_result with
               | Ok positions ->
                 List.fold positions ~init:0 ~f:(fun acc p -> acc + p.unrealized_pnl_cents)
               | Error _ -> ctx.pnl_tracker.session_unrealized_cents
             in
             let%bind bal_result = Sibyl_exchange.Paper.get_balance paper_conn in
             let equity = match bal_result with
               | Ok b -> b.total_equity_cents
               | Error _ -> ctx.pnl_tracker.last_equity_cents
             in
             Sibyl_trading.Pnl_tracker.update_mark ctx.pnl_tracker
               ~unrealized_cents:unrealized ~equity_cents:equity;
             return ()
           in
           let on_checkpoint () =
             let%bind pos_result = Sibyl_exchange.Paper.get_positions paper_conn in
             let positions = match pos_result with Ok p -> p | Error _ -> [] in
             let%bind bal_result = Sibyl_exchange.Paper.get_balance paper_conn in
             let balance =
               match bal_result with Ok b -> b | Error _ -> paper_conn.balance
             in
             ignore (Sibyl_risk.Kill_switch.update_equity ctx.kill_switch
               ~current_equity_cents:balance.total_equity_cents
               : Sibyl_risk.Kill_switch.event option);
             let ks_snapshot = Sibyl_risk.Kill_switch.snapshot_state ctx.kill_switch in
             let greeks_snap =
               let g = ctx.strategy.portfolio_greeks () in
               `Assoc
                 [ ("delta", `Float g.delta)
                 ; ("gamma", `Float g.gamma)
                 ; ("theta", `Float g.theta)
                 ; ("vega", `Float g.vega)
                 ; ("rho", `Float g.rho)
                 ]
             in
             let ckpt =
               Sibyl_trading.Checkpoint.from_paper_state
                 ~positions ~balance
                 ~cycle_count:trader_state.cycle_count
                 ~total_orders:trader_state.total_orders
                 ~kill_switch_state:ks_snapshot
                 ~order_tracker_state:(Sibyl_trading.Order_tracker.snapshot ctx.order_tracker)
                 ~slippage_state:(Sibyl_trading.Slippage.snapshot ctx.slippage)
                 ~pnl_tracker_state:(Sibyl_trading.Pnl_tracker.snapshot ctx.pnl_tracker)
                 ~greeks_snapshot:greeks_snap
                 ()
             in
             (match Sibyl_trading.Checkpoint.save ckpt ~path:ctx.checkpoint_path with
              | Ok () ->
                Sibyl_trading.Log.log_checkpoint ctx.logger
                  ~path:ctx.checkpoint_path
                  ~positions:(List.length positions)
                  ~cycle:trader_state.cycle_count
              | Error e ->
                Sibyl_trading.Log.log_error ctx.logger
                  ~message:(sprintf "checkpoint save: %s" e));
             return ()
           in
           (* Run the trading loop *)
           let%bind () =
             PaperTrader.run_with_strategy trader_state
               ~instruments:ctx.instruments ~strategy:ctx.strategy
               ?primary_underlying:ctx.primary_underlying
               ~kill_switch:ctx.kill_switch ~risk_limits:ctx.risk_limits
               ~interval:ctx.interval ~on_cycle ~on_checkpoint ~bridge:ctx.bridge
               ~position_limits:ctx.position_limits
               ?vpin:ctx.vpin ?execution_config:ctx.execution_config
               ?kyle_lambda:ctx.kyle_lambda ?propagator:ctx.propagator
               ?feed_metrics:ctx.feed_metrics ?exec_algorithm:ctx.exec_algorithm
               ~slippage:ctx.slippage ~order_tracker:ctx.order_tracker
               ~margin_cache:ctx.margin_cache
               ?liquidity_config:ctx.liquidity_config
               ?data_quality_gate:ctx.data_quality_gate
               ?cvar_gate:ctx.cvar_gate ?flash_crash:ctx.flash_crash
               ?vol_regime:ctx.vol_regime ~bridge_for_regime:ctx.bridge
               ?regime_max_stale_s:ctx.regime_max_stale_s
               ?signal_consumer:ctx.signal_consumer
               ?reconciliation_config:ctx.reconciliation_config
               ?margin_gate_config:ctx.margin_gate_config
               ~preflight:ctx.preflight ~logger:ctx.logger
               ~pnl_tracker:ctx.pnl_tracker
               ~cycle_timeout_s:ctx.config.cycle_timeout_s
               ~ipc_heartbeat_timeout_s:ctx.config.ipc_heartbeat_timeout_s ()
           in
           (* Graceful shutdown *)
           let%bind () =
             PaperTrader.graceful_shutdown trader_state
               ~owner:ctx.strategy.name
               ~kill_switch:ctx.kill_switch
               ~order_tracker:(Some ctx.order_tracker)
               ~bridge:(Some ctx.bridge)
               ~checkpoint_path:ctx.checkpoint_path
               ~logger:(Some ctx.logger)
               ~reason:"user shutdown"
               ~pnl_tracker:ctx.pnl_tracker
               ~strategy:ctx.strategy ()
           in
           (match live_feed_opt with
            | Some feed ->
              let%bind () = Sibyl_trading.Live_feed.disconnect feed in
              return (Ok ())
            | None -> return (Ok ()))))

(* ── Live subcommand (Deribit testnet/production) ── *)

let live_command =
  Async.Command.async_or_error
    ~summary:"Run live trading on Deribit (testnet by default)"
    (let%map_open.Command config_path =
       flag "-config"
         (optional_with_default "configs/testnet_delta_hedge.toml" string)
         ~doc:"PATH TOML config file (default: configs/testnet_delta_hedge.toml)"
     and checkpoint_override =
       flag "-checkpoint" (optional string)
         ~doc:"PATH Override checkpoint path from config"
     in
     fun () ->
       let open Async in
       (* Verify Deribit credentials before connecting *)
       (match Sys.getenv "DERIBIT_CLIENT_ID", Sys.getenv "DERIBIT_CLIENT_SECRET" with
        | Some _, Some _ -> ()
        | _ ->
          failwith "DERIBIT_CLIENT_ID and DERIBIT_CLIENT_SECRET env vars required");
       (* Connect to Deribit *)
       let%bind conn_result = Sibyl_exchange.Deribit_client.connect () in
       match conn_result with
       | Error e -> return (Error (Error.of_string (sprintf "Deribit connect: %s" e)))
       | Ok deribit_conn ->
         (* Get initial balance and positions from exchange *)
         let%bind bal_result = Sibyl_exchange.Deribit_client.get_balance deribit_conn in
         let initial_equity_cents = match bal_result with
           | Ok b -> b.total_equity_cents
           | Error _ -> 0
         in
         let%bind pos_result = Sibyl_exchange.Deribit_client.get_positions deribit_conn in
         let positions = match pos_result with Ok p -> p | Error _ -> [] in
         (* Build shared trading context — always preflight on live *)
         let ctx =
           build_trading_context ~config_path ?checkpoint_override
             ~positions ~initial_equity_cents ~preflight:true ()
         in
         if List.is_empty ctx.instruments
         then (
           let%bind () = Sibyl_exchange.Deribit_client.disconnect deribit_conn in
           return (Error (Error.of_string "No valid instruments configured")))
         else (
           Core.printf "\n";
           Core.printf "  Sibyl-DX Live Trading v0.3.0\n";
           Core.printf "  Mode        : %s\n"
             (if ctx.config.exchange.testnet then "TESTNET" else "PRODUCTION");
           Core.printf "  Strategy    : %s\n" ctx.config.strategy.name;
           Core.printf "  Instruments : %s\n"
             (String.concat ~sep:", " (List.map ctx.instruments ~f:instrument_to_string));
           Core.printf "  Checkpoint  : %s\n" ctx.checkpoint_path;
           Core.printf "  Balance     : $%d.%02d\n"
             (initial_equity_cents / 100) (initial_equity_cents mod 100);
           Core.printf "  Positions   : %d\n" (List.length positions);
           Core.printf "\n";
           (* Subscribe to live orderbook and ticker feeds *)
           let%bind () =
             Deferred.List.iter ~how:`Sequential ctx.instruments ~f:(fun inst ->
               Sibyl_exchange.Deribit_client.subscribe_orderbook deribit_conn inst
                 ~f:(fun _ob -> ()))
           in
           (* Extract unique underlyings for ticker subscriptions *)
           let underlyings =
             List.dedup_and_sort ~compare:String.compare
               (List.filter_map ctx.instruments ~f:(fun inst ->
                  match inst with
                  | Option { underlying; _ } | Future { underlying; _ } ->
                    Some underlying
                  | Binary _ -> None))
           in
           let%bind () =
             Deferred.List.iter ~how:`Sequential underlyings ~f:(fun underlying ->
               Sibyl_exchange.Deribit_client.subscribe_ticker deribit_conn ~underlying)
           in
           (* Create live trader *)
           let module DeribitTrader =
             Sibyl_trading.Trader.Make(Sibyl_exchange.Deribit_client) in
           let trader_state = DeribitTrader.create_state deribit_conn in
           (* Signal handlers: SIGTERM/SIGINT → graceful shutdown *)
           Async.Signal.handle [ Signal.term; Signal.int ] ~f:(fun signal ->
             Core.eprintf "Received %s, shutting down...\n"
               (Signal.to_string signal);
             Sibyl_trading.Log.log_event ctx.logger ~level:Warn
               ~event:"signal_received"
               ~fields:[ "signal", `String (Signal.to_string signal) ];
             trader_state.running <- false);
           (* SIGUSR1 → status dump *)
           Async.Signal.handle [ Signal.usr1 ] ~f:(fun _signal ->
             Sibyl_trading.Log.log_event ctx.logger ~level:Info
               ~event:"status_dump"
               ~fields:[ "cycle", `Int trader_state.cycle_count
                       ; "total_orders", `Int trader_state.total_orders ]);
           (* Log startup *)
           Sibyl_trading.Log.log_startup ctx.logger
             ~instruments:(List.map ctx.instruments ~f:instrument_to_string)
             ~strategy:ctx.config.strategy.name
             ~paper_mode:false;
           Core.printf "  Live trading active. Press Ctrl-C to exit.\n\n";
           let coord_bridge_live = Sibyl_ipc.Bridge.create () in
           let on_cycle (result : Sibyl_trading.Trader.cycle_result) =
             let greeks = ctx.strategy.portfolio_greeks () in
             let book : Sibyl_trading.Portfolio_greeks_coordinator.book =
               { total = greeks
               ; per_strategy = [ { name = ctx.strategy.name; greeks } ]
               ; n_options_positions = 0
               ; n_equity_positions = 0
               }
             in
             Sibyl_trading.Portfolio_greeks_coordinator.write_ipc
               ~bridge:coord_bridge_live ~book;
             Sibyl_trading.Log.log_cycle ctx.logger
               ~cycle:trader_state.cycle_count
               ~signals:result.signals_generated
               ~orders:result.orders_placed
               ~errors:result.errors
               ~net_delta:greeks.delta;
             (* Detect auth failure → trip kill switch *)
             List.iter result.errors ~f:(fun e ->
               match Sibyl_exchange.Exchange_error.parse_tag e with
               | Some Sibyl_exchange.Exchange_error.Auth_failed ->
                 Sibyl_risk.Kill_switch.trip ctx.kill_switch ~reason:e
               | _ -> ());
             (* Fresh P&L mark-to-market every cycle *)
             let%bind pos_result = Sibyl_exchange.Deribit_client.get_positions deribit_conn in
             let unrealized = match pos_result with
               | Ok positions ->
                 List.fold positions ~init:0 ~f:(fun acc p -> acc + p.unrealized_pnl_cents)
               | Error _ -> ctx.pnl_tracker.session_unrealized_cents
             in
             let%bind bal_result = Sibyl_exchange.Deribit_client.get_balance deribit_conn in
             let equity = match bal_result with
               | Ok b -> b.total_equity_cents
               | Error _ -> ctx.pnl_tracker.last_equity_cents
             in
             Sibyl_trading.Pnl_tracker.update_mark ctx.pnl_tracker
               ~unrealized_cents:unrealized ~equity_cents:equity;
             return ()
           in
           let on_checkpoint () =
             let%bind bal_result = Sibyl_exchange.Deribit_client.get_balance deribit_conn in
             let balance = match bal_result with
               | Ok b -> b
               | Error _ ->
                 { available_cents = 0; total_equity_cents = 0
                 ; margin_used_cents = 0; currency = BTC }
             in
             ignore (Sibyl_risk.Kill_switch.update_equity ctx.kill_switch
               ~current_equity_cents:balance.total_equity_cents
               : Sibyl_risk.Kill_switch.event option);
             let%bind pos_result = Sibyl_exchange.Deribit_client.get_positions deribit_conn in
             let positions = match pos_result with Ok p -> p | Error _ -> [] in
             let ks_snapshot = Sibyl_risk.Kill_switch.snapshot_state ctx.kill_switch in
             let greeks_snap =
               let g = ctx.strategy.portfolio_greeks () in
               `Assoc
                 [ ("delta", `Float g.delta); ("gamma", `Float g.gamma)
                 ; ("theta", `Float g.theta); ("vega", `Float g.vega)
                 ; ("rho", `Float g.rho) ]
             in
             let ckpt =
               Sibyl_trading.Checkpoint.from_paper_state
                 ~positions ~balance
                 ~cycle_count:trader_state.cycle_count
                 ~total_orders:trader_state.total_orders
                 ~kill_switch_state:ks_snapshot
                 ~order_tracker_state:(Sibyl_trading.Order_tracker.snapshot ctx.order_tracker)
                 ~slippage_state:(Sibyl_trading.Slippage.snapshot ctx.slippage)
                 ~pnl_tracker_state:(Sibyl_trading.Pnl_tracker.snapshot ctx.pnl_tracker)
                 ~greeks_snapshot:greeks_snap
                 ()
             in
             (match Sibyl_trading.Checkpoint.save ckpt ~path:ctx.checkpoint_path with
              | Ok () ->
                Sibyl_trading.Log.log_checkpoint ctx.logger
                  ~path:ctx.checkpoint_path
                  ~positions:(List.length positions)
                  ~cycle:trader_state.cycle_count
              | Error e ->
                Sibyl_trading.Log.log_error ctx.logger
                  ~message:(sprintf "checkpoint save: %s" e));
             return ()
           in
           (* Run the trading loop *)
           let%bind () =
             DeribitTrader.run_with_strategy trader_state
               ~instruments:ctx.instruments ~strategy:ctx.strategy
               ?primary_underlying:ctx.primary_underlying
               ~kill_switch:ctx.kill_switch ~risk_limits:ctx.risk_limits
               ~interval:ctx.interval ~on_cycle ~on_checkpoint ~bridge:ctx.bridge
               ~position_limits:ctx.position_limits
               ?vpin:ctx.vpin ?execution_config:ctx.execution_config
               ?kyle_lambda:ctx.kyle_lambda ?propagator:ctx.propagator
               ?feed_metrics:ctx.feed_metrics ?exec_algorithm:ctx.exec_algorithm
               ~slippage:ctx.slippage ~order_tracker:ctx.order_tracker
               ~margin_cache:ctx.margin_cache
               ?liquidity_config:ctx.liquidity_config
               ?data_quality_gate:ctx.data_quality_gate
               ?cvar_gate:ctx.cvar_gate ?flash_crash:ctx.flash_crash
               ?vol_regime:ctx.vol_regime ~bridge_for_regime:ctx.bridge
               ?regime_max_stale_s:ctx.regime_max_stale_s
               ?signal_consumer:ctx.signal_consumer
               ?reconciliation_config:ctx.reconciliation_config
               ?margin_gate_config:ctx.margin_gate_config
               ~preflight:true ~logger:ctx.logger
               ~pnl_tracker:ctx.pnl_tracker
               ~cycle_timeout_s:ctx.config.cycle_timeout_s
               ~ipc_heartbeat_timeout_s:ctx.config.ipc_heartbeat_timeout_s ()
           in
           (* Graceful shutdown *)
           let%bind () =
             DeribitTrader.graceful_shutdown trader_state
               ~owner:ctx.strategy.name
               ~kill_switch:ctx.kill_switch
               ~order_tracker:(Some ctx.order_tracker)
               ~bridge:(Some ctx.bridge)
               ~checkpoint_path:ctx.checkpoint_path
               ~logger:(Some ctx.logger)
               ~reason:"user shutdown"
               ~pnl_tracker:ctx.pnl_tracker
               ~strategy:ctx.strategy ()
           in
           let%bind () = Sibyl_exchange.Deribit_client.disconnect deribit_conn in
           return (Ok ())))

(* ── Paper-Alpaca subcommand (Alpaca paper trading API) ── *)

let paper_alpaca_command =
  Async.Command.async_or_error
    ~summary:"Run paper trading via Alpaca (US equity options + equity hedging)"
    (let%map_open.Command config_path =
       flag "-config"
         (optional_with_default "configs/paper_alpaca_delta_hedge.toml" string)
         ~doc:"PATH TOML config file (default: configs/paper_alpaca_delta_hedge.toml)"
     and checkpoint_override =
       flag "-checkpoint" (optional string)
         ~doc:"PATH Override checkpoint path from config"
     and preflight =
       flag "-preflight" no_arg
         ~doc:" Run connectivity checks before trading"
     in
     fun () ->
       let open Async in
       (* Verify Alpaca credentials *)
       (match Sys.getenv "ALPACA_API_KEY", Sys.getenv "ALPACA_API_SECRET" with
        | Some _, Some _ -> ()
        | _ ->
          failwith "ALPACA_API_KEY and ALPACA_API_SECRET env vars required");
       (* Connect to Alpaca paper trading *)
       let%bind conn_result = Sibyl_exchange.Alpaca_client.connect () in
       match conn_result with
       | Error e -> return (Error (Error.of_string (sprintf "Alpaca connect: %s" e)))
       | Ok alpaca_conn ->
         (* Get initial balance and positions from exchange *)
         let%bind bal_result = Sibyl_exchange.Alpaca_client.get_balance alpaca_conn in
         let initial_equity_cents = match bal_result with
           | Ok b -> b.total_equity_cents
           | Error _ -> 0
         in
         (* The LOSSLESS read: one row per position the broker returned, even
            one whose instrument did not parse. The startup guard must see
            those — an option this engine cannot parse is the most unaccounted
            position there is, and the lossy view would hand the guard an empty
            list and call it a clean account. *)
         let%bind pos_result =
           Sibyl_exchange.Alpaca_client.get_positions_with_class_raw alpaca_conn in
         (* Both views of that ONE read, derived together in the library. The
            trading view is fail-open ([] on a failed read, as always); the
            guard view keeps "the read failed" apart from "the account is
            empty", because only the second can justify CLEARING a latch.
            Deriving them here with two separate matches is what put a safety
            hole one careless edit away — see [Preflight.startup_views]. *)
         let positions_with_class, startup_position_evidence =
           Sibyl_trading.Preflight.startup_views pos_result
         in
         let positions = List.map positions_with_class ~f:fst in
         (* Build shared trading context *)
         let ctx =
           build_trading_context ~config_path ?checkpoint_override
             ~positions ~initial_equity_cents ~preflight ()
         in
         if List.is_empty ctx.instruments
         then (
           let%bind () = Sibyl_exchange.Alpaca_client.disconnect alpaca_conn in
           return (Error (Error.of_string "No valid instruments configured")))
         else (
           (try
              (* Restore a persisted kill-switch trip (T3 #4). Semantics: a CLEAN
                 shutdown writes kill_switch_state = None (graceful_shutdown
                 omits it), so a clean `systemctl restart` starts FRESH; a
                 CRASH/watchdog-kill leaves a per-cycle checkpoint whose
                 kill_switch_state carries the trip, so the restart starts
                 HALTED-BUT-ALIVE until the operator clears it (a clean restart,
                 or the SIBYL_DX_RESET_KILLSWITCH=1 escape hatch). Unlike
                 paper_command we do NOT reset — the deployed engine keeps a
                 programmatic trip sticky. *)
              (match Sys.getenv "SIBYL_DX_RESET_KILLSWITCH" with
               | Some ("1" | "true") ->
                 Core.printf "  Kill-switch : reset (SIBYL_DX_RESET_KILLSWITCH set) — pre-flight still trips on open positions unless SIBYL_DX_ALLOW_STARTUP_POSITIONS=1\n"
               | _ ->
                 (match Sibyl_trading.Checkpoint.load ~path:ctx.checkpoint_path with
                  | Ok (Some ckpt) ->
                    (match ckpt.kill_switch_state with
                     | Some snap ->
                       Sibyl_risk.Kill_switch.restore_state ctx.kill_switch snap;
                       if Sibyl_risk.Kill_switch.is_killed ctx.kill_switch then
                         Core.printf
                           "  Kill-switch : RESTORED (tripped) from checkpoint — halted until cleared\n"
                     | None -> ())
                  | Ok None -> ()
                  | Error e ->
                    Core.printf
                      "  Kill-switch : checkpoint load failed (%s) — starting fresh; pre-flight still guards open positions\n" e));
              (* Pre-flight (T3 #5): the CSP wheel ignores exchange positions and
                 flattens on shutdown, so a non-empty startup portfolio is
                 unaccounted — trip the switch (halted-but-alive: observable, no
                 crash-loop) rather than trade blind. Override with
                 SIBYL_DX_ALLOW_STARTUP_POSITIONS=1. A failed startup fetch
                 (positions = []) fails open: the T2-hardened transport already
                 retried, and a down venue can't trade (breaker). *)
              let allow_startup_positions =
                match Sys.getenv "SIBYL_DX_ALLOW_STARTUP_POSITIONS" with
                | Some ("1" | "true") -> true
                | _ -> false
              in
              (* Scope the count to the CSP wheel's own domain, trip on this
                 boot's verdict, and clear a latch that has outlived its cause
                 (#1848: 42 days halted, 8 restarts, a broker account reporting
                 0 positions throughout, because the pre-flight could only ever
                 TRIP and the trip is persisted and restored on every boot).

                 The sequence AND its ordering live in the library so they can
                 be tested; this only prints the result. *)
              (* Name every row the guard sees, from the same lossless read, so a
                 trip's count can be checked against the positions it counted. *)
              (match pos_result with
               | Ok rows ->
                 List.iter rows ~f:(fun row ->
                   Core.printf "  Pre-flight  : %s\n"
                     (Sibyl_trading.Preflight.startup_position_line row))
               | Error _ -> ());
              List.iter
                (Sibyl_trading.Preflight.apply_startup_latch
                   ~kill_switch:ctx.kill_switch
                   ~positions:startup_position_evidence
                   ~allow_override:allow_startup_positions)
                ~f:(fun line -> Core.printf "  Pre-flight  : %s\n" line)
            with exn ->
              Core.printf "  Startup     : hardening step raised (%s) — continuing\n" (Exn.to_string exn));
           Core.printf "\n";
           Core.printf "  Sibyl-DX Alpaca Paper Trading v0.3.0\n";
           Core.printf "  Exchange    : Alpaca (paper)\n";
           Core.printf "  Strategy    : %s\n" ctx.config.strategy.name;
           Core.printf "  Instruments : %s\n"
             (String.concat ~sep:", " (List.map ctx.instruments ~f:instrument_to_string));
           Core.printf "  Checkpoint  : %s\n" ctx.checkpoint_path;
           Core.printf "  Balance     : $%d.%02d\n"
             (initial_equity_cents / 100) (initial_equity_cents mod 100);
           Core.printf "  Positions   : %d\n" (List.length positions);
           Core.printf "\n";
           (* Create trader with Alpaca exchange *)
           let module AlpacaTrader =
             Sibyl_trading.Trader.Make(Sibyl_exchange.Alpaca_client) in
           let trader_state = AlpacaTrader.create_state alpaca_conn in
           (* Signal handlers: SIGTERM/SIGINT → graceful shutdown *)
           Async.Signal.handle [ Signal.term; Signal.int ] ~f:(fun signal ->
             Core.eprintf "Received %s, shutting down...\n"
               (Signal.to_string signal);
             Sibyl_trading.Log.log_event ctx.logger ~level:Warn
               ~event:"signal_received"
               ~fields:[ "signal", `String (Signal.to_string signal) ];
             AlpacaTrader.request_shutdown trader_state);
           (* SIGUSR1 → status dump *)
           Async.Signal.handle [ Signal.usr1 ] ~f:(fun _signal ->
             Sibyl_trading.Log.log_event ctx.logger ~level:Info
               ~event:"status_dump"
               ~fields:[ "cycle", `Int trader_state.cycle_count
                       ; "total_orders", `Int trader_state.total_orders ]);
           (* Log startup *)
           Sibyl_trading.Log.log_startup ctx.logger
             ~instruments:(List.map ctx.instruments ~f:instrument_to_string)
             ~strategy:ctx.config.strategy.name
             ~paper_mode:true;
           Core.printf "  Alpaca paper trading active. Press Ctrl-C to exit.\n\n";
           (* Flush the startup banner now — under systemd stdout is
              typically fully-buffered (not a tty), so without this the
              banner sits in libc's buffer until process exit, making any
              crash post-mortem read as if startup never logged. *)
           Out_channel.flush Out_channel.stdout;
           let coord_bridge_alpaca = Sibyl_ipc.Bridge.create () in
           let on_cycle (result : Sibyl_trading.Trader.cycle_result) =
             let greeks = ctx.strategy.portfolio_greeks () in
             (* Query positions once, use for both coordinator book + MTM *)
             let%bind pre_pos_result =
               Sibyl_exchange.Alpaca_client.get_positions alpaca_conn in
             let positions = match pre_pos_result with Ok p -> p | Error _ -> [] in
             let n_opts = List.count positions ~f:(fun p ->
               match p.instrument with Option _ -> true | _ -> false) in
             let n_eq = List.length positions - n_opts in
             let book : Sibyl_trading.Portfolio_greeks_coordinator.book =
               { total = greeks
               ; per_strategy = [ { name = ctx.strategy.name; greeks } ]
               ; n_options_positions = n_opts
               ; n_equity_positions = n_eq
               }
             in
             Sibyl_trading.Portfolio_greeks_coordinator.write_ipc
               ~bridge:coord_bridge_alpaca ~book;
             Sibyl_trading.Log.log_cycle ctx.logger
               ~cycle:trader_state.cycle_count
               ~signals:result.signals_generated
               ~orders:result.orders_placed
               ~errors:result.errors
               ~net_delta:greeks.delta;
             (* Detect auth failure → trip kill switch *)
             List.iter result.errors ~f:(fun e ->
               match Sibyl_exchange.Exchange_error.parse_tag e with
               | Some Sibyl_exchange.Exchange_error.Auth_failed ->
                 Sibyl_risk.Kill_switch.trip ctx.kill_switch ~reason:e
               | _ -> ());
             (* P&L mark-to-market — reuse positions fetched above *)
             let unrealized = match pre_pos_result with
               | Ok _ ->
                 List.fold positions ~init:0 ~f:(fun acc p -> acc + p.unrealized_pnl_cents)
               | Error _ -> ctx.pnl_tracker.session_unrealized_cents
             in
             let%bind bal_result = Sibyl_exchange.Alpaca_client.get_balance alpaca_conn in
             let equity = match bal_result with
               | Ok b -> b.total_equity_cents
               | Error _ -> ctx.pnl_tracker.last_equity_cents
             in
             Sibyl_trading.Pnl_tracker.update_mark ctx.pnl_tracker
               ~unrealized_cents:unrealized ~equity_cents:equity;
             return ()
           in
           let on_checkpoint () =
             let%bind bal_result = Sibyl_exchange.Alpaca_client.get_balance alpaca_conn in
             let balance = match bal_result with
               | Ok b -> b
               | Error _ ->
                 { available_cents = 0; total_equity_cents = 0
                 ; margin_used_cents = 0; currency = USD }
             in
             ignore (Sibyl_risk.Kill_switch.update_equity ctx.kill_switch
               ~current_equity_cents:balance.total_equity_cents
               : Sibyl_risk.Kill_switch.event option);
             let%bind pos_result = Sibyl_exchange.Alpaca_client.get_positions alpaca_conn in
             let positions = match pos_result with Ok p -> p | Error _ -> [] in
             let ks_snapshot = Sibyl_risk.Kill_switch.snapshot_state ctx.kill_switch in
             let greeks_snap =
               let g = ctx.strategy.portfolio_greeks () in
               `Assoc
                 [ ("delta", `Float g.delta); ("gamma", `Float g.gamma)
                 ; ("theta", `Float g.theta); ("vega", `Float g.vega)
                 ; ("rho", `Float g.rho) ]
             in
             let ckpt =
               Sibyl_trading.Checkpoint.from_paper_state
                 ~positions ~balance
                 ~cycle_count:trader_state.cycle_count
                 ~total_orders:trader_state.total_orders
                 ~kill_switch_state:ks_snapshot
                 ~order_tracker_state:(Sibyl_trading.Order_tracker.snapshot ctx.order_tracker)
                 ~slippage_state:(Sibyl_trading.Slippage.snapshot ctx.slippage)
                 ~pnl_tracker_state:(Sibyl_trading.Pnl_tracker.snapshot ctx.pnl_tracker)
                 ~greeks_snapshot:greeks_snap
                 ()
             in
             (match Sibyl_trading.Checkpoint.save ckpt ~path:ctx.checkpoint_path with
              | Ok () ->
                Sibyl_trading.Log.log_checkpoint ctx.logger
                  ~path:ctx.checkpoint_path
                  ~positions:(List.length positions)
                  ~cycle:trader_state.cycle_count
              | Error e ->
                Sibyl_trading.Log.log_error ctx.logger
                  ~message:(sprintf "checkpoint save: %s" e));
             return ()
           in
           (* Run the trading loop *)
           let%bind () =
             AlpacaTrader.run_with_strategy trader_state
               ~instruments:ctx.instruments ~strategy:ctx.strategy
               ?primary_underlying:ctx.primary_underlying
               ~kill_switch:ctx.kill_switch ~risk_limits:ctx.risk_limits
               ~interval:ctx.interval ~on_cycle ~on_checkpoint ~bridge:ctx.bridge
               ~position_limits:ctx.position_limits
               ?vpin:ctx.vpin ?execution_config:ctx.execution_config
               ?kyle_lambda:ctx.kyle_lambda ?propagator:ctx.propagator
               ?feed_metrics:ctx.feed_metrics ?exec_algorithm:ctx.exec_algorithm
               ~slippage:ctx.slippage ~order_tracker:ctx.order_tracker
               ~margin_cache:ctx.margin_cache
               ?liquidity_config:ctx.liquidity_config
               ?data_quality_gate:ctx.data_quality_gate
               ?cvar_gate:ctx.cvar_gate ?flash_crash:ctx.flash_crash
               ?vol_regime:ctx.vol_regime ~bridge_for_regime:ctx.bridge
               ?regime_max_stale_s:ctx.regime_max_stale_s
               ?signal_consumer:ctx.signal_consumer
               ?reconciliation_config:ctx.reconciliation_config
               ?margin_gate_config:ctx.margin_gate_config
               ~preflight:ctx.preflight ~logger:ctx.logger
               ~pnl_tracker:ctx.pnl_tracker
               ~cycle_timeout_s:ctx.config.cycle_timeout_s
               ~ipc_heartbeat_timeout_s:ctx.config.ipc_heartbeat_timeout_s ()
           in
           (* Graceful shutdown. [~fetch_with_class] scopes the flatten to
              ONLY our own "us_option" positions (issue #1545) — this account
              is SHARED with the Python equities sleeve (Festina), whose
              "us_equity" holdings a blind flatten must never touch. *)
           let%bind () =
             AlpacaTrader.graceful_shutdown trader_state
               ~owner:ctx.strategy.name
               ~kill_switch:ctx.kill_switch
               ~order_tracker:(Some ctx.order_tracker)
               ~bridge:(Some ctx.bridge)
               ~checkpoint_path:ctx.checkpoint_path
               ~logger:(Some ctx.logger)
               ~reason:"user shutdown"
               ~pnl_tracker:ctx.pnl_tracker
               ~strategy:ctx.strategy
               ~fetch_with_class:(fun () ->
                 Sibyl_exchange.Alpaca_client.get_positions_with_class alpaca_conn)
               ()
           in
           let%bind () = Sibyl_exchange.Alpaca_client.disconnect alpaca_conn in
           return (Ok ())))

(* ── paper-kalshi subcommand ──────────────────────
   Per the 2026-05-21 paper-trading audit Phase 4b: route Kalshi binary
   contracts (crypto strike, sports) through the OCaml DX engine so
   options + delta-hedge strategies can quote against Kalshi. Kalshi's
   client already satisfies the EXCHANGE interface — this command wires
   it into the same trading loop that paper-alpaca / paper-deribit use. *)

let paper_kalshi_command =
  Async.Command.async_or_error
    ~summary:"Run paper trading via Kalshi (binary prediction-market contracts)"
    (let%map_open.Command config_path =
       flag "-config"
         (optional_with_default "configs/paper_kalshi_dx.toml" string)
         ~doc:"PATH TOML config file (default: configs/paper_kalshi_dx.toml)"
     and checkpoint_override =
       flag "-checkpoint" (optional string)
         ~doc:"PATH Override checkpoint path from config"
     and preflight =
       flag "-preflight" no_arg
         ~doc:" Run connectivity checks before trading"
     in
     fun () ->
       let open Async in
       (* Verify Kalshi credentials. KALSHI_PRIVATE_KEY may be inline
          PEM or a file path; KalshiAuth.from_env() decides. *)
       (match Sys.getenv "KALSHI_KEY_ID", Sys.getenv "KALSHI_PRIVATE_KEY" with
        | Some _, Some _ -> ()
        | _ ->
          failwith "KALSHI_KEY_ID and KALSHI_PRIVATE_KEY env vars required");
       let%bind conn_result = Sibyl_exchange.Kalshi_client.connect () in
       match conn_result with
       | Error e -> return (Error (Error.of_string (sprintf "Kalshi connect: %s" e)))
       | Ok kalshi_conn ->
         let%bind bal_result = Sibyl_exchange.Kalshi_client.get_balance kalshi_conn in
         let initial_equity_cents = match bal_result with
           | Ok b -> b.total_equity_cents
           | Error _ -> 0
         in
         let%bind pos_result = Sibyl_exchange.Kalshi_client.get_positions kalshi_conn in
         let positions = match pos_result with Ok p -> p | Error _ -> [] in
         let ctx =
           build_trading_context ~config_path ?checkpoint_override
             ~positions ~initial_equity_cents ~preflight ()
         in
         if List.is_empty ctx.instruments
         then (
           let%bind () = Sibyl_exchange.Kalshi_client.disconnect kalshi_conn in
           return (Error (Error.of_string "No valid instruments configured")))
         else (
           Core.printf "\n";
           Core.printf "  Sibyl-DX Kalshi Paper Trading v0.3.0\n";
           Core.printf "  Exchange    : Kalshi\n";
           Core.printf "  Strategy    : %s\n" ctx.config.strategy.name;
           Core.printf "  Instruments : %s\n"
             (String.concat ~sep:", " (List.map ctx.instruments ~f:instrument_to_string));
           Core.printf "  Checkpoint  : %s\n" ctx.checkpoint_path;
           Core.printf "  Balance     : $%d.%02d\n"
             (initial_equity_cents / 100) (initial_equity_cents mod 100);
           Core.printf "  Positions   : %d\n" (List.length positions);
           Core.printf "\n";
           let module KalshiTrader =
             Sibyl_trading.Trader.Make(Sibyl_exchange.Kalshi_client) in
           let trader_state = KalshiTrader.create_state kalshi_conn in
           Async.Signal.handle [ Signal.term; Signal.int ] ~f:(fun signal ->
             Core.eprintf "Received %s, shutting down...\n"
               (Signal.to_string signal);
             Sibyl_trading.Log.log_event ctx.logger ~level:Warn
               ~event:"signal_received"
               ~fields:[ "signal", `String (Signal.to_string signal) ];
             trader_state.running <- false);
           Async.Signal.handle [ Signal.usr1 ] ~f:(fun _signal ->
             Sibyl_trading.Log.log_event ctx.logger ~level:Info
               ~event:"status_dump"
               ~fields:[ "cycle", `Int trader_state.cycle_count
                       ; "total_orders", `Int trader_state.total_orders ]);
           Sibyl_trading.Log.log_startup ctx.logger
             ~instruments:(List.map ctx.instruments ~f:instrument_to_string)
             ~strategy:ctx.config.strategy.name
             ~paper_mode:true;
           Core.printf "  Kalshi paper trading active. Press Ctrl-C to exit.\n\n";
           let on_cycle (result : Sibyl_trading.Trader.cycle_result) =
             let greeks = ctx.strategy.portfolio_greeks () in
             Sibyl_trading.Log.log_cycle ctx.logger
               ~cycle:trader_state.cycle_count
               ~signals:result.signals_generated
               ~orders:result.orders_placed
               ~errors:result.errors
               ~net_delta:greeks.delta;
             List.iter result.errors ~f:(fun e ->
               match Sibyl_exchange.Exchange_error.parse_tag e with
               | Some Sibyl_exchange.Exchange_error.Auth_failed ->
                 Sibyl_risk.Kill_switch.trip ctx.kill_switch ~reason:e
               | _ -> ());
             let%bind bal_result = Sibyl_exchange.Kalshi_client.get_balance kalshi_conn in
             let equity = match bal_result with
               | Ok b -> b.total_equity_cents
               | Error _ -> ctx.pnl_tracker.last_equity_cents
             in
             Sibyl_trading.Pnl_tracker.update_mark ctx.pnl_tracker
               ~unrealized_cents:0 ~equity_cents:equity;
             return ()
           in
           let on_checkpoint () =
             let%bind bal_result = Sibyl_exchange.Kalshi_client.get_balance kalshi_conn in
             let balance = match bal_result with
               | Ok b -> b
               | Error _ ->
                 { available_cents = 0; total_equity_cents = 0
                 ; margin_used_cents = 0; currency = USD }
             in
             ignore (Sibyl_risk.Kill_switch.update_equity ctx.kill_switch
               ~current_equity_cents:balance.total_equity_cents
               : Sibyl_risk.Kill_switch.event option);
             let%bind pos_result = Sibyl_exchange.Kalshi_client.get_positions kalshi_conn in
             let positions = match pos_result with Ok p -> p | Error _ -> [] in
             let ks_snapshot = Sibyl_risk.Kill_switch.snapshot_state ctx.kill_switch in
             let greeks_snap =
               let g = ctx.strategy.portfolio_greeks () in
               `Assoc
                 [ ("delta", `Float g.delta); ("gamma", `Float g.gamma)
                 ; ("theta", `Float g.theta); ("vega", `Float g.vega)
                 ; ("rho", `Float g.rho) ]
             in
             let ckpt =
               Sibyl_trading.Checkpoint.from_paper_state
                 ~positions ~balance
                 ~cycle_count:trader_state.cycle_count
                 ~total_orders:trader_state.total_orders
                 ~kill_switch_state:ks_snapshot
                 ~order_tracker_state:(Sibyl_trading.Order_tracker.snapshot ctx.order_tracker)
                 ~slippage_state:(Sibyl_trading.Slippage.snapshot ctx.slippage)
                 ~pnl_tracker_state:(Sibyl_trading.Pnl_tracker.snapshot ctx.pnl_tracker)
                 ~greeks_snapshot:greeks_snap
                 ()
             in
             (match Sibyl_trading.Checkpoint.save ckpt ~path:ctx.checkpoint_path with
              | Ok () ->
                Sibyl_trading.Log.log_checkpoint ctx.logger
                  ~path:ctx.checkpoint_path
                  ~positions:(List.length positions)
                  ~cycle:trader_state.cycle_count
              | Error e ->
                Sibyl_trading.Log.log_error ctx.logger
                  ~message:(sprintf "checkpoint save: %s" e));
             return ()
           in
           let%bind () =
             KalshiTrader.run_with_strategy trader_state
               ~instruments:ctx.instruments ~strategy:ctx.strategy
               ?primary_underlying:ctx.primary_underlying
               ~kill_switch:ctx.kill_switch ~risk_limits:ctx.risk_limits
               ~interval:ctx.interval ~on_cycle ~on_checkpoint ~bridge:ctx.bridge
               ~position_limits:ctx.position_limits
               ?vpin:ctx.vpin ?execution_config:ctx.execution_config
               ?kyle_lambda:ctx.kyle_lambda ?propagator:ctx.propagator
               ?feed_metrics:ctx.feed_metrics ?exec_algorithm:ctx.exec_algorithm
               ~slippage:ctx.slippage ~order_tracker:ctx.order_tracker
               ~margin_cache:ctx.margin_cache
               ?liquidity_config:ctx.liquidity_config
               ?data_quality_gate:ctx.data_quality_gate
               ?cvar_gate:ctx.cvar_gate ?flash_crash:ctx.flash_crash
               ?vol_regime:ctx.vol_regime ~bridge_for_regime:ctx.bridge
               ?regime_max_stale_s:ctx.regime_max_stale_s
               ?signal_consumer:ctx.signal_consumer
               ?reconciliation_config:ctx.reconciliation_config
               ?margin_gate_config:ctx.margin_gate_config
               ~preflight:ctx.preflight ~logger:ctx.logger
               ~pnl_tracker:ctx.pnl_tracker
               ~cycle_timeout_s:ctx.config.cycle_timeout_s
               ~ipc_heartbeat_timeout_s:ctx.config.ipc_heartbeat_timeout_s ()
           in
           let%bind () =
             KalshiTrader.graceful_shutdown trader_state
               ~owner:ctx.strategy.name
               ~kill_switch:ctx.kill_switch
               ~order_tracker:(Some ctx.order_tracker)
               ~bridge:(Some ctx.bridge)
               ~checkpoint_path:ctx.checkpoint_path
               ~logger:(Some ctx.logger)
               ~reason:"user shutdown"
               ~pnl_tracker:ctx.pnl_tracker
               ~strategy:ctx.strategy ()
           in
           let%bind () = Sibyl_exchange.Kalshi_client.disconnect kalshi_conn in
           return (Ok ())))

(* ── paper-ibkr subcommand ─────────────────────────
   Per the 2026-05-21 paper-trading audit Phase 4c: route IBKR futures /
   options (ES, MES, VX, ZN) through the OCaml DX engine. NOTE: the OCaml
   IBKR client (ocaml/lib/exchange/ibkr.ml) is a stub as of 2026-05-21
   — connect()/get_balance()/etc all return Error. This subcommand is
   wired so the unit + config scaffolding exists; the command will fail
   cleanly at the connect step until the IBKR socket+TWS protocol code
   lands. Phase B follow-up tracked in TODOS.md. *)

let paper_ibkr_command =
  Async.Command.async_or_error
    ~summary:"Run paper trading via IBKR (futures / options — IBKR client is a stub as of 2026-05-21)"
    (let%map_open.Command config_path =
       flag "-config"
         (optional_with_default "configs/paper_ibkr_dx.toml" string)
         ~doc:"PATH TOML config file (default: configs/paper_ibkr_dx.toml)"
     and checkpoint_override =
       flag "-checkpoint" (optional string)
         ~doc:"PATH Override checkpoint path from config"
     and preflight =
       flag "-preflight" no_arg
         ~doc:" Run connectivity checks before trading"
     in
     fun () ->
       let open Async in
       let%bind conn_result = Sibyl_exchange.Ibkr.connect () in
       match conn_result with
       | Error e ->
         (* Expected today — the IBKR client is a stub. Logged so the
            systemd unit's failure mode is clear in journalctl. *)
         Core.eprintf "[paper-ibkr] IBKR connect failed (stub client): %s\n" e;
         return (Error (Error.of_string (sprintf "IBKR connect: %s" e)))
       | Ok ibkr_conn ->
         let%bind bal_result = Sibyl_exchange.Ibkr.get_balance ibkr_conn in
         let initial_equity_cents = match bal_result with
           | Ok b -> b.total_equity_cents
           | Error _ -> 0
         in
         let%bind pos_result = Sibyl_exchange.Ibkr.get_positions ibkr_conn in
         let positions = match pos_result with Ok p -> p | Error _ -> [] in
         let ctx =
           build_trading_context ~config_path ?checkpoint_override
             ~positions ~initial_equity_cents ~preflight ()
         in
         if List.is_empty ctx.instruments
         then (
           let%bind () = Sibyl_exchange.Ibkr.disconnect ibkr_conn in
           return (Error (Error.of_string "No valid instruments configured")))
         else (
           Core.printf "\n";
           Core.printf "  Sibyl-DX IBKR Paper Trading v0.3.0\n";
           Core.printf "  Exchange    : IBKR (paper)\n";
           Core.printf "  Strategy    : %s\n" ctx.config.strategy.name;
           Core.printf "  Instruments : %s\n"
             (String.concat ~sep:", " (List.map ctx.instruments ~f:instrument_to_string));
           Core.printf "  Checkpoint  : %s\n" ctx.checkpoint_path;
           Core.printf "\n";
           let module IbkrTrader =
             Sibyl_trading.Trader.Make(Sibyl_exchange.Ibkr) in
           let trader_state = IbkrTrader.create_state ibkr_conn in
           Async.Signal.handle [ Signal.term; Signal.int ] ~f:(fun signal ->
             Core.eprintf "Received %s, shutting down...\n"
               (Signal.to_string signal);
             trader_state.running <- false);
           let on_cycle (result : Sibyl_trading.Trader.cycle_result) =
             let greeks = ctx.strategy.portfolio_greeks () in
             Sibyl_trading.Log.log_cycle ctx.logger
               ~cycle:trader_state.cycle_count
               ~signals:result.signals_generated
               ~orders:result.orders_placed
               ~errors:result.errors
               ~net_delta:greeks.delta;
             return ()
           in
           let on_checkpoint () = return () in
           let%bind () =
             IbkrTrader.run_with_strategy trader_state
               ~instruments:ctx.instruments ~strategy:ctx.strategy
               ?primary_underlying:ctx.primary_underlying
               ~kill_switch:ctx.kill_switch ~risk_limits:ctx.risk_limits
               ~interval:ctx.interval ~on_cycle ~on_checkpoint ~bridge:ctx.bridge
               ~position_limits:ctx.position_limits
               ?vpin:ctx.vpin ?execution_config:ctx.execution_config
               ?kyle_lambda:ctx.kyle_lambda ?propagator:ctx.propagator
               ?feed_metrics:ctx.feed_metrics ?exec_algorithm:ctx.exec_algorithm
               ~slippage:ctx.slippage ~order_tracker:ctx.order_tracker
               ~margin_cache:ctx.margin_cache
               ?liquidity_config:ctx.liquidity_config
               ?data_quality_gate:ctx.data_quality_gate
               ?cvar_gate:ctx.cvar_gate ?flash_crash:ctx.flash_crash
               ?vol_regime:ctx.vol_regime ~bridge_for_regime:ctx.bridge
               ?regime_max_stale_s:ctx.regime_max_stale_s
               ?signal_consumer:ctx.signal_consumer
               ?reconciliation_config:ctx.reconciliation_config
               ?margin_gate_config:ctx.margin_gate_config
               ~preflight:ctx.preflight ~logger:ctx.logger
               ~pnl_tracker:ctx.pnl_tracker
               ~cycle_timeout_s:ctx.config.cycle_timeout_s
               ~ipc_heartbeat_timeout_s:ctx.config.ipc_heartbeat_timeout_s ()
           in
           let%bind () = Sibyl_exchange.Ibkr.disconnect ibkr_conn in
           return (Ok ())))

(* ── festina-write subcommand ─────────────────── *)

(** Approximate per-underlying spot price as the median strike of the
    chain. Works well when the chain spans a symmetric ±X% band around
    spot (typical for liquid US equity option chains). For thin chains
    or one-sided strike distributions this is a coarse estimate — the
    operator should hand-set spot_prices via a wire-on IPC feed once
    that lands. *)
let approximate_spot_from_chain
      (ticker : Sibyl_ipc.Message.options_chain_ticker)
  : float
  =
  let strikes = List.map ticker.contracts ~f:(fun c -> c.strike) in
  let sorted =
    List.filter strikes ~f:(fun s -> Float.(s > 0.0))
    |> List.sort ~compare:Float.compare
  in
  let n = List.length sorted in
  if n = 0
  then 0.0
  else if n mod 2 = 1
  then List.nth_exn sorted (n / 2)
  else (
    let a = List.nth_exn sorted ((n / 2) - 1) in
    let b = List.nth_exn sorted (n / 2) in
    (a +. b) /. 2.0)

let festina_write_command =
  Command.basic
    ~summary:
      "Calibrate live SVI surface and emit Festina source artifacts \
       (vol_term.json / vrp.json / stress_headroom.json) to the IPC dir"
    (let%map_open.Command ipc_base =
       flag
         "-ipc-base"
         (optional_with_default "/tmp/sibyl-dx" string)
         ~doc:"PATH IPC base dir (default: /tmp/sibyl-dx)"
     and tte_front_days =
       flag
         "-tte-front-days"
         (optional_with_default 30.0 float)
         ~doc:"FLOAT Front-month TTE in days (default: 30)"
     and tte_back_days =
       flag
         "-tte-back-days"
         (optional_with_default 90.0 float)
         ~doc:"FLOAT Back-month TTE in days (default: 90)"
     and enable_bates =
       flag
         "-enable-bates"
         no_arg
         ~doc:
           " Compute stress_headroom via Bates Monte Carlo against the \
            realized_tail baseline (default: SVI left-wing-slope proxy). \
            Used during the shadow soak to compare real-MC vs proxy values \
            side-by-side in the journal; flip on in production after one \
            week of agreement."
     in
     fun () ->
       let bridge = Sibyl_ipc.Bridge.create ~base_dir:ipc_base () in
       match Sibyl_ipc.Bridge.read_options_chain bridge with
       | Error e ->
         eprintf "festina-write: failed to read options_chain.json: %s\n" e;
         exit 2
       | Ok None ->
         eprintf
           "festina-write: no options_chain.json at %s — nothing to write.\n"
           ipc_base;
         exit 1
       | Ok (Some chain) ->
         (* Prefer the Python-side `spot_prices.json` IPC feed (free
            Alpaca equity quotes via scripts/spot_prices_service.py).
            Fall back to the median-strike approximation only when the
            ticker isn't present in the feed. *)
         let real_spots = Sibyl_ipc.Bridge.read_spot_prices bridge in
         let real_spots_table = Hashtbl.create (module String) in
         List.iter real_spots ~f:(fun (t, p) ->
           Hashtbl.set real_spots_table ~key:t ~data:p);
         printf
           "festina-write: loaded %d spot prices from spot_prices.json\n"
           (Hashtbl.length real_spots_table);
         let spot_prices = Hashtbl.create (module String) in
         let fallbacks = ref 0 in
         List.iter chain.tickers ~f:(fun t ->
           let spot =
             match Hashtbl.find real_spots_table t.underlying with
             | Some p -> p
             | None ->
               incr fallbacks;
               approximate_spot_from_chain t
           in
           Hashtbl.set spot_prices ~key:t.underlying ~data:spot);
         if !fallbacks > 0
         then
           printf
             "festina-write: %d underlying(s) fell back to median-strike \
              spot (no real quote)\n"
             !fallbacks;
         let surfaces =
           Sibyl_trading.Live_surface.calibrate_all ~bridge ~spot_prices
         in
         printf
           "festina-write: calibrated %d underlyings from %d total in chain\n"
           (List.length surfaces)
           (List.length chain.tickers);
         match
           Sibyl_trading.Festina_writer.write_all
             ~tte_front_days
             ~tte_back_days
             ~enable_bates
             bridge
             surfaces
         with
         | Error e ->
           eprintf "festina-write: writer failed: %s\n" e;
           exit 1
         | Ok () ->
           printf
             "festina-write: wrote vol_term.json + vrp.json + \
              stress_headroom.json to %s\n"
             ipc_base;
           (* FU2 PR-3: optional ES futures stress headroom (Bates path).
              Gated by env flag so the substrate ships defaulted-off; the
              soak runbook flips it on after a week of side-by-side
              journaling against the equity path. *)
           let es_enabled =
             match Sys.getenv "SIBYL_FESTINA_ES_BATES_ENABLED" with
             | Some ("1" | "true" | "TRUE") -> true
             | _ -> false
           in
           if es_enabled
           then (
             match Sibyl_trading.Es_surface.calibrate ~bridge with
             | None ->
               printf
                 "festina-write: ES surface unavailable (no chain or fit \
                  failed) — skipping es_stress_headroom.json\n"
             | Some es_surface ->
               (match
                  Sibyl_trading.Festina_writer.write_es_stress_headroom
                    ~enable_bates
                    bridge
                    es_surface
                with
                | Ok () ->
                  printf
                    "festina-write: wrote es_stress_headroom.json to %s\n"
                    ipc_base
                | Error e ->
                  eprintf
                    "festina-write: es_stress_headroom writer failed: %s\n"
                    e;
                  exit 1)))

(* ── nn-forward subcommand ────────────────────── *)

(** One-shot NN forward pass: read a JSON request from stdin, emit the outputs
    as JSON to stdout. This is the shared quant-kernel boundary (ADR-007):
    Python invokes `sibyl-dx nn-forward` so its hedge-policy inference runs the
    *same* OCaml code path the production `Deep_hedger` strategy uses, rather
    than a hand-maintained NumPy twin. The dispatch logic lives in
    {!Sibyl_kernel.Handlers} so the one-shot command and the persistent `serve`
    daemon share one implementation.

    Request : \{ "weights": \{ "layers": [...] \},
                "normalizer": \{ "means": [...], "stds": [...] \}?,
                "inputs": [[float, ...], ...] \}
    Response: \{ "outputs": [[float, ...], ...] \}
    On any error, prints \{ "error": "<msg>" \} to stdout and exits 1. *)
let nn_forward_command =
  Command.basic
    ~summary:
      "Run Nn_inference forward passes over a JSON request from stdin \
       (shared quant kernel; emits {\"outputs\":[[...]]} on stdout)"
    (Command.Param.return (fun () ->
       let emit json =
         printf "%s\n" (Yojson.Safe.to_string json);
         Out_channel.flush Out_channel.stdout
       in
       let content = In_channel.input_all In_channel.stdin in
       match Or_error.try_with (fun () -> Yojson.Safe.from_string content) with
       | Error e ->
         emit (`Assoc [ "error", `String (sprintf "invalid JSON on stdin: %s" (Error.to_string_hum e)) ]);
         exit 1
       | Ok json ->
         (match Sibyl_kernel.Handlers.handle_nn_forward json with
          | Ok result -> emit result
          | Error msg ->
            emit (`Assoc [ "error", `String msg ]);
            exit 1)))

(* ── serve subcommand (ADR-007 A2) ────────────── *)

(** Transport-agnostic JSON-RPC line handler shared by the stdio and
    Unix-domain-socket serve loops. Parses one newline-delimited request and
    returns the response object; a malformed or failing request yields an error
    response, and a handler that raises is caught — so a single bad request can
    NEVER kill the serve loop.

    Request : \{ "id": <any>, "method": "<name>", "params": \{...\} \}
    Response: \{ "id": <same>, "result": \{...\} \}  | \{ "id": <same>, "error": "<msg>" \} *)
let kernel_handle_line ~surface_state ~surface_mutex line : Yojson.Safe.t =
  match Or_error.try_with (fun () -> Yojson.Safe.from_string line) with
  | Error e ->
    `Assoc
      [ "id", `Null
      ; "error", `String (sprintf "invalid JSON: %s" (Error.to_string_hum e))
      ]
  | Ok req ->
    let id = Yojson.Safe.Util.member "id" req in
    let params =
      match Yojson.Safe.Util.member "params" req with
      | `Null -> `Assoc []
      | p -> p
    in
    (match Yojson.Safe.Util.member "method" req with
     | `String meth ->
       (* Defense in depth: even if a handler raises, never kill the loop. *)
       let result =
         try
           if String.is_prefix meth ~prefix:"surface."
           then (
             (* Stateful: serialize all Surface_state / Incremental access. The
                socket serve loop is thread-per-connection and Incremental is not
                thread-safe; the pure Handlers.dispatch path needs no lock. *)
             Caml_threads.Mutex.lock surface_mutex;
             Exn.protect
               ~f:(fun () -> Sibyl_trading.Surface_state.handle_rpc surface_state meth params)
               ~finally:(fun () -> Caml_threads.Mutex.unlock surface_mutex))
           else Sibyl_kernel.Handlers.dispatch meth params
         with
         | exn -> Error (sprintf "handler raised: %s" (Exn.to_string exn))
       in
       (match result with
        | Ok r -> `Assoc [ "id", id; "result", r ]
        | Error msg -> `Assoc [ "id", id; "error", `String msg ])
     | _ -> `Assoc [ "id", id; "error", `String "missing or non-string 'method'" ])

(** Serve the JSON-RPC kernel over a Unix-domain socket at [socket_path], one
    OS thread per connection. A persistent per-process stdio daemon serializes
    the fleet behind whichever client connected first; a socket with
    thread-per-connection lets the whole sibyl-dx systemd fleet share ONE warm
    kernel concurrently (the ADR-007 "future work" that unblocks per-tick hosts).

    Blocking [Core_unix] sockets + [Thread] — deliberately NOT Async, same
    rationale as the stdio loop (Async shadows printf and runs its own
    scheduler; the serve path is a plain blocking loop). The kernel handlers are
    pure, so concurrent connections share no mutable state. SIGPIPE is ignored
    so a client that hangs up mid-write raises EPIPE on that one connection
    instead of killing the daemon. *)
let _serve_max_connections = 256
let _serve_accept_error_exit_threshold = 100

let serve_on_socket socket_path =
  if String.is_empty socket_path then (
    (* Guards `serve -socket ${SIBYL_DX_KERNEL_SOCK}` expanding empty (a botched
       /etc/sibyl/env edit): binding ADDR_UNIX "" raises, and Restart=always
       would crash-loop. Exit with a clear message instead. *)
    Out_channel.output_string Out_channel.stderr
      "sibyl-dx serve: -socket path is empty (check SIBYL_DX_KERNEL_SOCK)\n";
    Out_channel.flush Out_channel.stderr;
    Stdlib.exit 1);
  Stdlib.Sys.set_signal Stdlib.Sys.sigpipe Stdlib.Sys.Signal_ignore;
  (* Remove a stale socket file from a previous run before binding. *)
  (try Core_unix.unlink socket_path with _ -> ());
  let listen_fd =
    Core_unix.socket ~domain:Core_unix.PF_UNIX ~kind:Core_unix.SOCK_STREAM ~protocol:0 ()
  in
  (* Owner-only, fail-closed: tighten umask so bind CREATES the socket at 0600
     (no world-connectable window), then restore. The chmod is belt-and-braces;
     the socket carries arbitrary pricing RPC — a local trust boundary. *)
  let old_umask = Core_unix.umask 0o177 in
  Core_unix.bind listen_fd ~addr:(Core_unix.ADDR_UNIX socket_path);
  ignore (Core_unix.umask old_umask : int);
  (try Core_unix.chmod socket_path ~perm:0o600 with _ -> ());
  Core_unix.listen listen_fd ~backlog:64;
  Out_channel.output_string Out_channel.stderr
    (sprintf "sibyl-dx serve: listening on unix:%s\n" socket_path);
  Out_channel.flush Out_channel.stderr;
  (* One shared Incremental surface-state graph for the whole daemon; the mutex
     serializes all access because connections are served on separate threads and
     Incremental is single-threaded (Phase B, incremental-live-risk.md). *)
  let surface_state = Sibyl_trading.Surface_state.create () in
  let surface_mutex = Caml_threads.Mutex.create () in
  (* Bound concurrent connection threads so a buggy/abusive same-user client
     that opens connections without closing can't grow threads unbounded. *)
  let conn_mutex = Caml_threads.Mutex.create () in
  let conn_count = ref 0 in
  let with_lock f =
    Caml_threads.Mutex.lock conn_mutex;
    Exn.protect ~f ~finally:(fun () -> Caml_threads.Mutex.unlock conn_mutex)
  in
  let serve_conn conn_fd =
    let release_slot () = with_lock (fun () -> decr conn_count) in
    (* [dup] so the in/out channels own distinct fds: closing one must not leave
       the other's GC finalizer to double-close a since-recycled descriptor. *)
    match Or_error.try_with (fun () -> Core_unix.dup conn_fd) with
    | Error _ ->
      (* dup failed (e.g. EMFILE near the fd limit): the channels never took
         ownership of conn_fd, so close it ourselves — otherwise it leaks and
         compounds toward fd exhaustion. *)
      (try Core_unix.close conn_fd with _ -> ());
      release_slot ()
    | Ok out_fd ->
      let in_chan = Core_unix.in_channel_of_descr conn_fd in
      let out_chan = Core_unix.out_channel_of_descr out_fd in
      let respond json =
        Out_channel.output_string out_chan (Yojson.Safe.to_string json);
        Out_channel.newline out_chan;
        Out_channel.flush out_chan
      in
      let rec loop () =
        match In_channel.input_line in_chan with
        | None -> () (* client closed: clean per-connection shutdown *)
        | Some line ->
          let line = String.strip line in
          if not (String.is_empty line) then
            respond (kernel_handle_line ~surface_state ~surface_mutex line);
          loop ()
      in
      (try loop () with _ -> ());
      (try In_channel.close in_chan with _ -> ()); (* closes conn_fd *)
      (try Out_channel.close out_chan with _ -> ()); (* closes out_fd *)
      release_slot ()
  in
  let spawn conn_fd =
    let admit = with_lock (fun () ->
      if !conn_count >= _serve_max_connections then false
      else (incr conn_count; true))
    in
    if not admit then
      (* At capacity: refuse rather than spawn an unbounded thread. *)
      (try Core_unix.close conn_fd with _ -> ())
    else (
      match Or_error.try_with (fun () -> Caml_threads.Thread.create serve_conn conn_fd) with
      | Ok (_ : Caml_threads.Thread.t) -> ()
      | Error _ ->
        (* Thread creation failed (e.g. resource ceiling): reclaim the fd and
           the slot we just reserved so we don't leak either. *)
        (try Core_unix.close conn_fd with _ -> ());
        with_lock (fun () -> decr conn_count))
  in
  let rec accept_loop consecutive_errors =
    let consecutive_errors =
      match Or_error.try_with (fun () -> Core_unix.accept listen_fd) with
      | Ok (conn_fd, _addr) ->
        spawn conn_fd;
        0
      | Error _ ->
        (* A persistent accept error (EMFILE on fd exhaustion, EBADF on a dead
           listen fd) would otherwise pin a CPU in a zero-delay retry spin —
           and a spinning process never exits, so systemd Restart=always never
           fires. Back off, and after a sustained run of failures exit non-zero
           so systemd restarts us with a fresh socket. Transient errors (EINTR,
           ECONNABORTED) reset the counter on the next success. *)
        Caml_threads.Thread.delay 0.05;
        let n = consecutive_errors + 1 in
        if n > _serve_accept_error_exit_threshold then (
          Out_channel.output_string Out_channel.stderr
            "sibyl-dx serve: too many consecutive accept errors; exiting for restart\n";
          Out_channel.flush Out_channel.stderr;
          Stdlib.exit 1);
        n
    in
    accept_loop consecutive_errors
  in
  accept_loop 0

(** Persistent JSON-RPC kernel. Default: one request/response per line on
    stdin/stdout, looping until EOF (one client, what the {!DxKernel} spawn
    fallback uses). With [-socket PATH]: a shared Unix-domain-socket daemon
    (see {!serve_on_socket}). Either way the OCaml/Core startup cost is paid
    ONCE, so the Python client gets sub-ms calls instead of ~30-80 ms
    spawn-per-call. *)
let serve_command =
  Command.basic
    ~summary:
      "Run a persistent JSON-RPC quant-kernel daemon (stdin/stdout by default, \
       or -socket PATH for a shared Unix-domain-socket daemon; ADR-007 A2)"
    (let%map_open.Command socket_path =
       flag "-socket" (optional string)
         ~doc:
           "PATH Serve on a Unix-domain socket instead of stdio (one thread per \
            connection, so the sibyl-dx fleet can share one warm kernel)"
     in
     fun () ->
       match socket_path with
       | Some path -> serve_on_socket path
       | None ->
         let surface_state = Sibyl_trading.Surface_state.create () in
         let surface_mutex = Caml_threads.Mutex.create () in
         let respond json =
           Out_channel.output_string Out_channel.stdout (Yojson.Safe.to_string json);
           Out_channel.newline Out_channel.stdout;
           Out_channel.flush Out_channel.stdout
         in
         let rec loop () =
           match In_channel.input_line In_channel.stdin with
           | None -> () (* EOF: clean shutdown *)
           | Some line ->
             let line = String.strip line in
             if not (String.is_empty line) then
               respond (kernel_handle_line ~surface_state ~surface_mutex line);
             loop ()
         in
         loop ())

(* ── Main ────────────────────────────────────── *)

let command =
  Command.group
    ~summary:"Sibyl-DX: Derivatives trading system"
    [ "price", price_command
    ; "iv", iv_command
    ; "risk", risk_command
    ; "paper", paper_command
    ; "paper-alpaca", paper_alpaca_command
    ; "paper-kalshi", paper_kalshi_command
    ; "paper-ibkr", paper_ibkr_command
    ; "live", live_command
    ; "status", status_command
    ; "backtest", backtest_command
    ; "festina-write", festina_write_command
    ; "nn-forward", nn_forward_command
    ; "serve", serve_command
    ]

let () = Command_unix.run ~version:"0.3.0" command