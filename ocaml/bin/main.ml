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
           (* Get delta hedge config *)
           let dh_config =
             Option.value config.strategy.delta_hedge
               ~default:Sibyl_config.Schema.default_delta_hedge
           in
           (* Parse hedge instrument *)
           let hedge_instrument =
             match Sibyl_exchange.Deribit.parse_instrument_name
                     dh_config.hedge_instrument with
             | Some inst -> inst
             | None ->
               (* Fallback to BTC perpetual *)
               Future
                 { underlying = "BTC"; expiry = Perpetual
                 ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }
           in
           (* Get current positions for portfolio init *)
           let%bind pos_result = Sibyl_exchange.Paper.get_positions paper_conn in
           let positions = match pos_result with Ok p -> p | Error _ -> [] in
           (* Build delta hedge strategy *)
           let dh_state = ref
             (Sibyl_trading.Delta_hedge.create
                { tolerance = dh_config.hedge_tolerance
                ; hedge_instrument
                ; max_hedge_lots = dh_config.max_hedge_lots
                ; rate = config.rate
                ; vol_override = None
                }
                ~positions
                ~spot_price:0.0)  (* updated by live feed *)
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
           (* Strategy record wrapping delta hedge closures *)
           let strategy : Sibyl_trading.Strategy_intf.strategy =
             { name = config.strategy.name
             ; on_tick = (fun orderbooks ->
                 (* Update spot price from live feed or first orderbook *)
                 let spot =
                   match live_feed_opt with
                   | Some feed ->
                     let sp = Sibyl_trading.Live_feed.spot_price feed in
                     if Float.(sp > 0.0) then sp
                     else
                       List.find_map orderbooks ~f:(fun ob ->
                         match mid_price_cents ob with
                         | Some mid -> Some (Float.of_int mid /. 100.0)
                         | None -> None)
                       |> Option.value ~default:0.0
                   | None ->
                     List.find_map orderbooks ~f:(fun ob ->
                       match mid_price_cents ob with
                       | Some mid -> Some (Float.of_int mid /. 100.0)
                       | None -> None)
                     |> Option.value ~default:0.0
                 in
                 if Float.(spot > 0.0) then
                   dh_state := Sibyl_trading.Delta_hedge.update_spot !dh_state ~spot_price:spot;
                 (* Delta hedge processes each orderbook individually *)
                 let signals =
                   List.concat_map orderbooks ~f:(fun ob ->
                     let sigs, new_state =
                       Sibyl_trading.Delta_hedge.on_tick !dh_state ob
                     in
                     dh_state := new_state;
                     sigs)
                 in
                 (* Log signals *)
                 List.iter signals ~f:(fun (s : Sibyl_trading.Strategy_intf.signal) ->
                   Sibyl_trading.Log.log_signal logger
                     ~instrument:(instrument_to_string s.instrument)
                     ~side:(match s.side with Buy -> "BUY" | Sell -> "SELL")
                     ~quantity:s.quantity
                     ~price_cents:s.price_cents
                     ~reason:s.reason);
                 signals)
             ; on_fill = (fun (fill : fill) ->
                 dh_state := Sibyl_trading.Delta_hedge.on_fill !dh_state fill)
             ; portfolio_greeks = (fun () ->
                 (!dh_state).portfolio.aggregate)
             }
           in
           let interval =
             Time_float.Span.of_sec dh_config.rebalance_interval_s
           in
           let on_cycle (result : Sibyl_trading.Trader.cycle_result) =
             Sibyl_trading.Log.log_cycle logger
               ~cycle:trader_state.cycle_count
               ~signals:result.signals_generated
               ~orders:result.orders_placed
               ~errors:result.errors
               ~net_delta:(!dh_state).portfolio.net_delta;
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
                 ~kill_switch_state:ks_snapshot ()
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
               ~position_limits ?vpin ?execution_config ()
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
    ]

let () = Command_unix.run ~version:"0.3.0" command
