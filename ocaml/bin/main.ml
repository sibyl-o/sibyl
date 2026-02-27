(** Sibyl-DX CLI — derivatives trading system.

    Built with Core_command for structured argument parsing.

    Usage:
      sibyl-dx price -spot 95000 -strike 100000 -vol 0.65
      sibyl-dx iv -spot 95000 -strike 100000 -price 5000
      sibyl-dx risk -show
      sibyl-dx paper -config configs/paper_delta_hedge.toml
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
       (* Parse instruments *)
       let instruments =
         List.filter_map config.instruments ~f:(fun name ->
           match Sibyl_exchange.Deribit.parse_instrument_name name with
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
         let parse_instrument_or_default name =
           match Sibyl_exchange.Deribit.parse_instrument_name name with
           | Some inst -> inst
           | None ->
             Future { underlying = "BTC"; expiry = Perpetual
                    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }
         in
         let strategy_factory () =
           match config.strategy.name with
           | "vol_arb" ->
             let va_config =
               Option.value config.strategy.vol_arb
                 ~default:Sibyl_config.Schema.default_vol_arb
             in
             let va_strat_config : Sibyl_trading.Vol_arb.config =
               { entry_z = va_config.entry_z
               ; exit_z = va_config.exit_z
               ; max_lots = va_config.max_lots
               ; refit_ticks = va_config.refit_ticks
               ; instrument = parse_instrument_or_default va_config.hedge_instrument
               ; rate = config.rate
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
               ; instrument = parse_instrument_or_default mm_schema.mm_instrument
               ; refresh_threshold_pct = mm_schema.refresh_threshold_pct
               ; adverse_threshold_bps = mm_schema.adverse_threshold_bps
               ; adverse_eval_delay_s = mm_schema.adverse_eval_delay_s
               ; adverse_spread_mult = mm_schema.adverse_spread_mult
               }
             in
             Sibyl_trading.Market_maker.create_strategy ~config:mm_config ()
           | _ ->
             let dh_config =
               Option.value config.strategy.delta_hedge
                 ~default:Sibyl_config.Schema.default_delta_hedge
             in
             let dh_strat_config : Sibyl_trading.Delta_hedge.config =
               { tolerance = dh_config.hedge_tolerance
               ; hedge_instrument = parse_instrument_or_default dh_config.hedge_instrument
               ; max_hedge_lots = dh_config.max_hedge_lots
               ; rate = config.rate
               ; vol_override = None
               }
             in
             Sibyl_trading.Delta_hedge.create_strategy
               ~config:dh_strat_config ~positions:[] ~spot_price:0.0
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
     in
     fun () ->
       let open Async in
       (* Load config *)
       let config = Sibyl_config.Config.load config_path in
       let checkpoint_path =
         Option.value checkpoint_override ~default:config.checkpoint_path
       in
       (* Initialize logger *)
       let logger =
         Sibyl_trading.Log.create
           ~min_level:(Sibyl_trading.Log.level_of_string config.log_level)
           ?path:config.log_path ()
       in
       (* Parse instruments *)
       let instruments =
         List.filter_map config.instruments ~f:(fun name ->
           match Sibyl_exchange.Deribit.parse_instrument_name name with
           | Some inst -> Some inst
           | None ->
             Core.eprintf "  Warning: could not parse instrument '%s'\n" name;
             None)
       in
       if List.is_empty instruments
       then return (Error (Error.of_string "No valid instruments configured"))
       else (
         Core.printf "\n";
         Core.printf "  Sibyl-DX Paper Trading v0.3.0\n";
         Core.printf "  Strategy    : %s\n" config.strategy.name;
         Core.printf "  Instruments : %s\n"
           (String.concat ~sep:", " (List.map instruments ~f:instrument_to_string));
         Core.printf "  Checkpoint  : %s\n" checkpoint_path;
         Core.printf "  Log level   : %s\n" config.log_level;
         Core.printf "\n";
         (* Connect paper client *)
         let%bind paper_result = Sibyl_exchange.Paper.connect () in
         match paper_result with
         | Error e -> return (Error (Error.of_string e))
         | Ok paper_conn ->
           (* Set initial balance from config *)
           paper_conn.balance <-
             { paper_conn.balance with
               available_cents = config.risk.initial_balance_cents
             ; total_equity_cents = config.risk.initial_balance_cents
             };
           (* Risk setup — create kill switch BEFORE checkpoint restore *)
           let ks_config : Sibyl_risk.Kill_switch.config =
             { max_daily_loss_pct = config.risk.max_daily_loss_pct
             ; max_drawdown_pct = config.risk.max_drawdown_pct
             ; max_consecutive_errors = config.risk.max_consecutive_errors
             }
           in
           let kill_switch =
             Sibyl_risk.Kill_switch.create
               ~initial_equity_cents:config.risk.initial_balance_cents
               ~config:ks_config ()
           in
           (* Restore checkpoint if exists *)
           let initial_cycle, initial_orders =
             match Sibyl_trading.Checkpoint.load ~path:checkpoint_path with
             | Ok (Some ckpt) ->
               Core.printf "  Restoring checkpoint from %s\n" ckpt.saved_at;
               Core.printf "  Restored %d positions, cycle %d\n"
                 (List.length ckpt.positions) ckpt.cycle_count;
               Sibyl_trading.Checkpoint.restore_to_paper paper_conn ckpt;
               (* Restore kill switch state *)
               Option.iter ckpt.kill_switch_state ~f:(fun ks_json ->
                 Sibyl_risk.Kill_switch.restore_state kill_switch ks_json;
                 Core.printf "  Restored kill switch state\n");
               (ckpt.cycle_count, ckpt.total_orders)
             | Ok None ->
               Core.printf "  No checkpoint found — starting fresh\n";
               (0, 0)
             | Error e ->
               Core.printf "  Warning: checkpoint load failed: %s\n" e;
               (0, 0)
           in
           (* Parse instrument helper — fallback to BTC perpetual *)
           let parse_instrument_or_default name =
             match Sibyl_exchange.Deribit.parse_instrument_name name with
             | Some inst -> inst
             | None ->
               Future
                 { underlying = "BTC"; expiry = Perpetual
                 ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }
           in
           (* Get current positions for portfolio init *)
           let%bind pos_result = Sibyl_exchange.Paper.get_positions paper_conn in
           let positions = match pos_result with Ok p -> p | Error _ -> [] in
           (* Build strategy and interval based on config.strategy.name *)
           let strategy, interval =
             match config.strategy.name with
             | "vol_arb" ->
               let va_config =
                 Option.value config.strategy.vol_arb
                   ~default:Sibyl_config.Schema.default_vol_arb
               in
               let va_strat_config : Sibyl_trading.Vol_arb.config =
                 { entry_z = va_config.entry_z
                 ; exit_z = va_config.exit_z
                 ; max_lots = va_config.max_lots
                 ; refit_ticks = va_config.refit_ticks
                 ; instrument = parse_instrument_or_default va_config.hedge_instrument
                 ; rate = config.rate
                 }
               in
               let strat =
                 Sibyl_trading.Vol_arb.create_strategy
                   ~config:va_strat_config ~spot_price:0.0
               in
               (* Vol arb uses a 5s default interval *)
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
                 ; instrument = parse_instrument_or_default mm_schema.mm_instrument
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
            | name ->
               (* Default to delta_hedge for "delta_hedge" or unknown names *)
               if not (String.equal name "delta_hedge") then
                 Core.eprintf "  Warning: unknown strategy '%s', defaulting to delta_hedge\n" name;
               let dh_config =
                 Option.value config.strategy.delta_hedge
                   ~default:Sibyl_config.Schema.default_delta_hedge
               in
               let dh_strat_config : Sibyl_trading.Delta_hedge.config =
                 { tolerance = dh_config.hedge_tolerance
                 ; hedge_instrument = parse_instrument_or_default dh_config.hedge_instrument
                 ; max_hedge_lots = dh_config.max_hedge_lots
                 ; rate = config.rate
                 ; vol_override = None
                 }
               in
               let strat =
                 Sibyl_trading.Delta_hedge.create_strategy
                   ~config:dh_strat_config ~positions ~spot_price:0.0
               in
               (strat, Time_float.Span.of_sec dh_config.rebalance_interval_s)
           in
           let risk_limits : Sibyl_risk.Greeks_risk.limits =
             { max_abs_delta = config.risk.max_abs_delta
             ; max_abs_gamma = config.risk.max_abs_gamma
             ; max_abs_vega = config.risk.max_abs_vega
             ; max_concentration = config.risk.max_concentration
             }
           in
           (* IPC bridge for cross-system coordination *)
           let bridge = Sibyl_ipc.Bridge.create () in
           (* Position limits *)
           let position_limits : Sibyl_risk.Position_limits.config =
             { max_position_pct = config.risk.max_position_pct
             ; max_exposure_pct = config.risk.max_exposure_pct
             ; max_underlying_pct = config.risk.max_underlying_pct
             ; min_margin_reserve_pct = config.risk.min_margin_reserve_pct
             }
           in
           (* VPIN toxicity gate *)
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
           (* Almgren-Chriss execution scheduler config *)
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
           (* Kyle Lambda estimator *)
           let kyle_lambda = match config.kyle_lambda with
             | None -> None
             | Some klc ->
               Some (Sibyl_trading.Kyle_lambda.create
                 ~config:{ window = klc.window
                         ; min_observations = klc.min_observations
                         ; regularization = klc.regularization } ())
           in
           (* Propagator impact model *)
           let propagator = match config.propagator with
             | None -> None
             | Some pc ->
               Some (Sibyl_trading.Propagator.create
                 ~config:{ eta = pc.eta; delta = pc.delta; gamma = pc.gamma
                         ; min_calibration_fills = pc.min_calibration_fills
                         ; recalibrate_interval = pc.recalibrate_interval
                         ; regularization = 1e-6 } ())
           in
           (* Feed metrics tracker *)
           let feed_metrics = match config.feed_metrics with
             | None -> None
             | Some fmc ->
               Some (Sibyl_trading.Feed_metrics.create
                 ~config:{ window = fmc.window
                         ; report_interval = fmc.report_interval } ())
           in
           (* Execution algorithm *)
           let exec_algorithm = match config.execution with
             | None -> None
             | Some ec ->
               (match ec.algorithm with
                | "twap" -> Some (Sibyl_trading.Trader.TWAP ec.n_steps)
                | "vwap" -> Some (Sibyl_trading.Trader.VWAP_uniform ec.n_steps)
                | _ -> Some Sibyl_trading.Trader.AC)
           in
           (* Order tracker *)
           let order_tracker =
             Sibyl_trading.Order_tracker.create
               ~config:{ stale_threshold_s = config.stale_order_threshold_s
                       ; max_tracked = 500 } ()
           in
           (* Slippage tracker *)
           let slippage = Sibyl_trading.Slippage.create () in
           (* Margin cache *)
           let initial_balance = paper_conn.balance in
           let margin_cache =
             Sibyl_trading.Margin_cache.create
               ~initial_balance
               ~ttl_s:config.margin_cache_ttl_s ()
           in
           (* Risk gates (optional — from config) *)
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
           (* Regime awareness (optional) *)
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
           (* Create trader *)
           let module PaperTrader = Sibyl_trading.Trader.Make(Sibyl_exchange.Paper) in
           let trader_state = PaperTrader.create_state paper_conn in
           trader_state.cycle_count <- initial_cycle;
           trader_state.total_orders <- initial_orders;
           (* Log startup *)
           Sibyl_trading.Log.log_startup logger
             ~instruments:(List.map instruments ~f:instrument_to_string)
             ~strategy:config.strategy.name
             ~paper_mode:config.exchange.paper_mode;
           (* Try to connect live feed (optional — works without Deribit creds) *)
           let%bind live_feed_opt =
             let%bind feed_result =
               Sibyl_trading.Live_feed.create ~paper:paper_conn
             in
             match feed_result with
             | Ok feed ->
               Core.printf "  Live feed   : connected to Deribit %s\n"
                 (if config.exchange.testnet then "testnet" else "production");
               let%bind () = Sibyl_trading.Live_feed.subscribe feed ~instruments in
               Core.printf "  Subscribed  : %d instruments\n"
                 (List.length instruments);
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
           let on_cycle (result : Sibyl_trading.Trader.cycle_result) =
             let greeks = strategy.portfolio_greeks () in
             Sibyl_trading.Log.log_cycle logger
               ~cycle:trader_state.cycle_count
               ~signals:result.signals_generated
               ~orders:result.orders_placed
               ~errors:result.errors
               ~net_delta:greeks.delta;
             return ()
           in
           let on_checkpoint () =
             let%bind pos_result = Sibyl_exchange.Paper.get_positions paper_conn in
             let positions = match pos_result with Ok p -> p | Error _ -> [] in
             let%bind bal_result = Sibyl_exchange.Paper.get_balance paper_conn in
             let balance =
               match bal_result with Ok b -> b | Error _ -> paper_conn.balance
             in
             (* Update kill switch equity tracking *)
             ignore (Sibyl_risk.Kill_switch.update_equity kill_switch
               ~current_equity_cents:balance.total_equity_cents
               : Sibyl_risk.Kill_switch.event option);
             let ks_snapshot = Sibyl_risk.Kill_switch.snapshot_state kill_switch in
             let ckpt =
               Sibyl_trading.Checkpoint.from_paper_state
                 ~positions ~balance
                 ~cycle_count:trader_state.cycle_count
                 ~total_orders:trader_state.total_orders
                 ~kill_switch_state:ks_snapshot
                 ~order_tracker_state:(Sibyl_trading.Order_tracker.snapshot order_tracker)
                 ~slippage_state:(Sibyl_trading.Slippage.snapshot slippage)
                 ()
             in
             (match Sibyl_trading.Checkpoint.save ckpt ~path:checkpoint_path with
              | Ok () ->
                Sibyl_trading.Log.log_checkpoint logger
                  ~path:checkpoint_path
                  ~positions:(List.length positions)
                  ~cycle:trader_state.cycle_count
              | Error e ->
                Sibyl_trading.Log.log_error logger
                  ~message:(sprintf "checkpoint save: %s" e));
             return ()
           in
           (* Run the trading loop *)
           let%bind () =
             PaperTrader.run_with_strategy trader_state
               ~instruments ~strategy ~kill_switch ~risk_limits
               ~interval ~on_cycle ~on_checkpoint ~bridge
               ~position_limits ?vpin ?execution_config
               ?kyle_lambda ?propagator ?feed_metrics ?exec_algorithm
               ~slippage ~order_tracker ~margin_cache
               ?liquidity_config ?data_quality_gate ?cvar_gate ?flash_crash
               ?vol_regime ~bridge_for_regime:bridge
               ?regime_max_stale_s ()
           in
           (* Flatten positions on shutdown if configured *)
           let%bind () =
             if config.flatten_on_shutdown then
               PaperTrader.flatten_positions trader_state ~kill_switch
             else return ()
           in
           (* Cleanup *)
           Sibyl_trading.Log.close logger;
           (match live_feed_opt with
            | Some feed ->
              let%bind () = Sibyl_trading.Live_feed.disconnect feed in
              return (Ok ())
            | None -> return (Ok ()))))

(* ── Main ────────────────────────────────────── *)

let command =
  Command.group
    ~summary:"Sibyl-DX: Derivatives trading system"
    [ "price", price_command
    ; "iv", iv_command
    ; "risk", risk_command
    ; "paper", paper_command
    ; "status", status_command
    ; "backtest", backtest_command
    ]

let () = Command_unix.run ~version:"0.3.0" command
