(** Tests for trader loop with strategy integration (kill switch, risk checks, slicing). *)

open! Core
open! Async
open Sibyl_contract.Instrument

let run_async f = Thread_safe.block_on_async_exn f

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

module PaperTrader = Sibyl_trading.Trader.Make(Sibyl_exchange.Paper)

let make_ob () =
  { instrument = btc_perp
  ; bids = [ { price_cents = 9500_00; quantity = 100 } ]
  ; asks = [ { price_cents = 9510_00; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

(** Build a trivial strategy that returns [signals] on every tick. *)
let make_strategy ?(fill_cb = fun _ -> ()) signals =
  Sibyl_trading.Strategy_intf.
    { name = "test"
    ; on_tick = (fun _obs _regime -> signals)
    ; on_fill = fill_cb
    ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
    ; get_vol_arb_status = None
    }

(* -- Kill switch blocks everything ----------- *)

let test_kill_switch_blocks () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    Sibyl_risk.Kill_switch.trip kill_switch ~reason:"test halt";
    let tick_called = ref false in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ _regime -> tick_called := true; [])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check bool) "tick not called" false !tick_called;
    Alcotest.(check int) "1 error" 1 (List.length result.errors);
    Alcotest.(check bool) "contains KILLED" true
      (String.is_prefix (List.hd_exn result.errors) ~prefix:"KILLED");
    return ())

(* Real halt-file failures must block the actual cycle before on_tick. *)
let test_ipc_halt_file case =
  run_async (fun () ->
    let base_dir = Core_unix.mkdtemp
      (Filename.concat (Stdlib.Filename.get_temp_dir_name ()) "sibyl_halt_cycle_") in
    let bridge = Sibyl_ipc.Bridge.create ~base_dir () in
    let path = Filename.concat base_dir "halt.json" in
    (match case with
     | "corrupt" | "already_killed" -> Out_channel.write_all path ~data:"{broken"
     | "unreadable" -> Core_unix.mkdir path
     | "dangling" -> Core_unix.symlink ~target:(Filename.concat base_dir "absent-target")
         ~link_name:path
     | "valid" -> ignore (Sibyl_ipc.Bridge.write_halt bridge ~reason:"operator stop")
     | "clear" -> Out_channel.write_all path
         ~data:"{\"halted\":false,\"source\":\"sibyl\",\"reason\":\"clear\",\"halted_at\":\"2026-09-17T12:00:00Z\"}"
     | _ -> ());
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    if String.equal case "already_killed" then
      Sibyl_risk.Kill_switch.trip kill_switch ~reason:"original risk stop";
    let tick_called = ref false in
    let strategy = { (make_strategy []) with
      on_tick = (fun _ _ -> tick_called := true; []) } in
    let%bind result = PaperTrader.run_strategy_cycle state
      ~instruments:[btc_perp] ~strategy ~kill_switch
      ~risk_limits:Sibyl_risk.Greeks_risk.default_limits ~bridge () in
    let blocks = List.mem ["corrupt"; "unreadable"; "dangling"; "valid"; "already_killed"] case ~equal:String.equal in
    Alcotest.(check bool) "tick blocked on bad halt" (not blocks) !tick_called;
    Alcotest.(check bool) "kill switch" blocks (Sibyl_risk.Kill_switch.is_killed kill_switch);
    Alcotest.(check int) "no orders" 0 result.orders_placed;
    if String.equal case "already_killed" then
      Alcotest.(check (option string)) "original cause retained" (Some "original risk stop")
        (Sibyl_risk.Kill_switch.reason kill_switch);
    return ())

(* -- Risk violation blocks signal ------------ *)

let test_risk_violation_blocks () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits : Sibyl_risk.Greeks_risk.limits =
      { max_abs_delta = 0.001; max_abs_gamma = 50.0
      ; max_abs_vega = 10000.0; max_concentration = 0.30 } in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ _regime ->
          [ { instrument = btc_perp; side = Buy; price_cents = 9510_00
            ; quantity = 1; reason = "test" } ])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () ->
          Sibyl_contract.Greeks.{ delta = 50.0; gamma = 0.0; theta = 0.0
                                ; vega = 0.0; rho = 0.0 })
      ; get_vol_arb_status = None
      } in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check int) "1 signal generated" 1 result.signals_generated;
    Alcotest.(check int) "0 orders placed" 0 result.orders_placed;
    Alcotest.(check bool) "has risk error" true
      (List.exists result.errors ~f:(fun e ->
         String.is_substring e ~substring:"risk violation"));
    return ())

(* -- Normal cycle: strategy called -- *)

let test_normal_cycle () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let tick_called = ref false in
    let fill_called = ref false in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _obs _regime ->
          tick_called := true;
          [ { instrument = btc_perp; side = Buy; price_cents = 9510_00
            ; quantity = 1; reason = "test signal" } ])
      ; on_fill = (fun _ -> fill_called := true)
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check bool) "tick called" true !tick_called;
    Alcotest.(check bool) "fill called" true !fill_called;
    Alcotest.(check int) "1 signal" 1 result.signals_generated;
    Alcotest.(check int) "1 order" 1 result.orders_placed;
    Alcotest.(check int) "0 errors" 0 (List.length result.errors);
    return ())

(* -- Checkpoint callback invoked ------------- *)

let test_checkpoint_callback () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let checkpoint_called = ref false in
    let strategy = make_strategy [] in
    let cycle_count = ref 0 in
    let on_cycle _result =
      cycle_count := !cycle_count + 1;
      if !cycle_count >= 1 then PaperTrader.stop state;
      return ()
    in
    let on_checkpoint () =
      checkpoint_called := true;
      return ()
    in
    let%bind () =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(Time_float.Span.of_sec 0.001)
        ~on_cycle ~on_checkpoint ()
    in
    Alcotest.(check bool) "checkpoint called" true !checkpoint_called;
    Alcotest.(check int) "1 cycle" 1 !cycle_count;
    return ())

(* -- Empty instruments ----------------------- *)

let test_empty_instruments () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy [] in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[] ~strategy ~kill_switch ~risk_limits ()
    in
    Alcotest.(check int) "0 signals" 0 result.signals_generated;
    Alcotest.(check int) "0 orders" 0 result.orders_placed;
    Alcotest.(check int) "0 errors" 0 (List.length result.errors);
    return ())

(* -- Multiple instruments -- on_tick gets all OBs -- *)

let test_multiple_instruments () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let eth_perp = Future
      { underlying = "ETH"; expiry = Perpetual
      ; multiplier = 1; tick_size_cents = 1; exchange = Deribit } in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    Sibyl_exchange.Paper.inject_orderbook conn
      { instrument = eth_perp
      ; bids = [ { price_cents = 3500_00; quantity = 50 } ]
      ; asks = [ { price_cents = 3510_00; quantity = 50 } ]
      ; timestamp = Time_ns.now () };
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let obs_received = ref 0 in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun obs _regime ->
          obs_received := List.length obs;
          [])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let%bind _result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp; eth_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    (* on_tick receives ALL orderbooks at once *)
    Alcotest.(check int) "2 orderbooks" 2 !obs_received;
    return ())

(* -- Fill creates correct fill record -------- *)

let test_fill_record () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let received_fill = ref None in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ _regime ->
          [ { instrument = btc_perp; side = Buy; price_cents = 9510_00
            ; quantity = 2; reason = "test" } ])
      ; on_fill = (fun fill -> received_fill := Some fill)
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let%bind _result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits ()
    in
    (match !received_fill with
     | Some fill ->
       Alcotest.(check bool) "buy side" true (equal_side fill.side Buy);
       Alcotest.(check int) "qty 2" 2 fill.quantity;
       Alcotest.(check bool) "has order_id" true
         (String.is_prefix fill.order_id ~prefix:"PAPER-")
     | None -> Alcotest.fail "no fill received");
    return ())

(* -- Execution slicing: small order not sliced -- *)

let test_small_order_no_slice () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 5; reason = "small order" } ] in
    let exec_config : Sibyl_trading.Almgren_chriss.config =
      { risk_aversion = 1e-6; temporary_impact = 0.1
      ; permanent_impact = 0.01; volatility = 0.02; n_steps = 5
      ; slice_threshold = 10 } in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    (* qty 5 < threshold 10, so no slicing *)
    Alcotest.(check int) "1 order" 1 result.orders_placed;
    Alcotest.(check int) "no pending" 0 (PaperTrader.pending_slice_count state);
    return ())

(* -- Execution slicing: large order gets sliced -- *)

let test_large_order_sliced () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 20; reason = "large order" } ] in
    let exec_config : Sibyl_trading.Almgren_chriss.config =
      { risk_aversion = 1e-6; temporary_impact = 0.1
      ; permanent_impact = 0.01; volatility = 0.02; n_steps = 5
      ; slice_threshold = 10 } in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    (* First slice executed, rest queued *)
    Alcotest.(check int) "1 order" 1 result.orders_placed;
    Alcotest.(check bool) "has pending" true
      (PaperTrader.pending_slice_count state > 0);
    return ())

(* -- Pending slices drain across cycles -- *)

let test_slices_drain () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    (* First cycle: generate large order *)
    let first_cycle = ref true in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ _regime ->
          if !first_cycle then (
            first_cycle := false;
            [ { Sibyl_trading.Strategy_intf.instrument = btc_perp; side = Buy
              ; price_cents = 9510_00; quantity = 20; reason = "large" } ])
          else [])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let exec_config : Sibyl_trading.Almgren_chriss.config =
      { risk_aversion = 1e-6; temporary_impact = 0.1
      ; permanent_impact = 0.01; volatility = 0.02; n_steps = 3
      ; slice_threshold = 10 } in
    (* Cycle 1: first slice + queue remaining *)
    let%bind result1 =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    Alcotest.(check int) "cycle 1: 1 order" 1 result1.orders_placed;
    Alcotest.(check bool) "cycle 1: has pending" true
      (PaperTrader.pending_slice_count state > 0);
    (* Cycle 2: drain one more slice (no new signals) *)
    let%bind result2 =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    (* Cycle 2 should execute a pending slice *)
    Alcotest.(check int) "cycle 2: 1 order from pending" 1 result2.orders_placed;
    (* Cycle 3: drain last slice *)
    let%bind result3 =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    Alcotest.(check int) "cycle 3: 1 order from pending" 1 result3.orders_placed;
    (* After 3 cycles all slices should be drained *)
    Alcotest.(check int) "all drained" 0 (PaperTrader.pending_slice_count state);
    return ())

(* -- Kill switch clears pending slices -- *)

let test_kill_clears_slices () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 20; reason = "large" } ] in
    let exec_config : Sibyl_trading.Almgren_chriss.config =
      { risk_aversion = 1e-6; temporary_impact = 0.1
      ; permanent_impact = 0.01; volatility = 0.02; n_steps = 5
      ; slice_threshold = 10 } in
    (* Cycle 1: generate slices *)
    let%bind _ =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    Alcotest.(check bool) "has pending" true
      (PaperTrader.pending_slice_count state > 0);
    (* Trip kill switch *)
    Sibyl_risk.Kill_switch.trip kill_switch ~reason:"emergency";
    let%bind _ =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    Alcotest.(check int) "pending cleared" 0
      (PaperTrader.pending_slice_count state);
    return ())

(* -- New signal replaces pending slices -- *)

let test_new_signal_replaces_pending () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let cycle = ref 0 in
    let strategy = Sibyl_trading.Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ _regime ->
          cycle := !cycle + 1;
          (* Every cycle generates a new large order *)
          [ { Sibyl_trading.Strategy_intf.instrument = btc_perp; side = Buy
            ; price_cents = 9510_00; quantity = 20
            ; reason = sprintf "order-%d" !cycle } ])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let exec_config : Sibyl_trading.Almgren_chriss.config =
      { risk_aversion = 1e-6; temporary_impact = 0.1
      ; permanent_impact = 0.01; volatility = 0.02; n_steps = 5
      ; slice_threshold = 10 } in
    (* Cycle 1 *)
    let%bind _ =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    let pending_1 = PaperTrader.pending_slice_count state in
    (* Cycle 2: new signal should replace old pending *)
    let%bind _ =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~execution_config:exec_config ()
    in
    let pending_2 = PaperTrader.pending_slice_count state in
    (* Should have same number of pending (replaced, not accumulated) *)
    Alcotest.(check int) "replaced not accumulated" pending_1 pending_2;
    return ())

(* -- Delta hedge create_strategy -- *)

let test_delta_hedge_strategy_record () =
  let strategy = Sibyl_trading.Delta_hedge.create_strategy
    ~config:{ tolerance = 0.5; hedge_instrument = btc_perp
            ; max_hedge_lots = 10; rate = 0.05; hedge_vol = Model 0.65; delta_convention = BS_delta
            ; use_whalley_wilmott = false; transaction_cost = 0.001; risk_aversion = 3.0 }
    ~positions:[] ~spot_price:95000.0 () in
  Alcotest.(check string) "name" "delta_hedge" strategy.name;
  let signals = strategy.on_tick [] None in
  Alcotest.(check int) "no signals empty OB" 0 (List.length signals)

(* -- Vol arb create_strategy -- *)

let test_vol_arb_strategy_record () =
  let strategy = Sibyl_trading.Vol_arb.create_strategy
    ~config:{ entry_z = 2.0; exit_z = 0.5; max_lots = 5; refit_ticks = 10
            ; instrument = btc_perp; rate = 0.05; surface_model = SVI }
    ~spot_price:95000.0 in
  Alcotest.(check string) "name" "vol_arb" strategy.name;
  let signals = strategy.on_tick [] None in
  Alcotest.(check int) "no signals no surface" 0 (List.length signals)

(* -- TWAP dispatch test -- *)

let test_twap_dispatch () =
  let config : Sibyl_trading.Algo_execution.twap_config =
    { n_steps = 5; min_slice_quantity = 1 } in
  let slices = Sibyl_trading.Algo_execution.twap_schedule config ~total_quantity:50 in
  Alcotest.(check int) "5 slices" 5 (List.length slices);
  let total = List.fold slices ~init:0 ~f:(fun acc (s : Sibyl_trading.Almgren_chriss.trade_slice) -> acc + s.quantity) in
  Alcotest.(check int) "total 50" 50 total

(* -- VWAP dispatch test -- *)

let test_vwap_dispatch () =
  let config = Sibyl_trading.Algo_execution.default_vwap in
  let profile = [| 1.0; 2.0; 3.0; 2.0; 1.0 |] in
  let slices = Sibyl_trading.Algo_execution.vwap_schedule config
    ~total_quantity:90 ~volume_profile:profile in
  Alcotest.(check int) "5 slices" 5 (List.length slices);
  let total = List.fold slices ~init:0 ~f:(fun acc (s : Sibyl_trading.Almgren_chriss.trade_slice) -> acc + s.quantity) in
  Alcotest.(check int) "total 90" 90 total

(* -- Kyle Lambda integration test -- *)

let test_kyle_lambda_integration () =
  let kl = Sibyl_trading.Kyle_lambda.create
    ~config:{ window = 10; min_observations = 3; regularization = 1e-8 } () in
  List.iter [ (1.0, 10.0); (2.0, 20.0); (3.0, 30.0); (1.5, 15.0); (2.5, 25.0) ]
    ~f:(fun (dp, v) -> Sibyl_trading.Kyle_lambda.update kl ~price_change:dp ~signed_volume:v);
  Alcotest.(check bool) "lambda estimated" true
    (Option.is_some (Sibyl_trading.Kyle_lambda.lambda kl))

(* -- Propagator integration test -- *)

let test_propagator_integration () =
  let p = Sibyl_trading.Propagator.create
    ~config:{ Sibyl_trading.Propagator.default_config with
              min_calibration_fills = 3; recalibrate_interval = 5 } () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.01 ~time_horizon_s:60.0 in
  Alcotest.(check bool) "predicts before calibration" true Float.(impact > 0.0)

(* -- Feed metrics integration test -- *)

let test_feed_metrics_integration () =
  let fm = Sibyl_trading.Feed_metrics.create () in
  for _ = 1 to 5 do
    Sibyl_trading.Feed_metrics.record_order fm ~instrument:"BTC-PERPETUAL";
    Sibyl_trading.Feed_metrics.record_fill fm ~instrument:"BTC-PERPETUAL" ~latency_ms:3.0
  done;
  Alcotest.(check (float 0.01)) "100% fill rate" 1.0
    (Sibyl_trading.Feed_metrics.fill_rate fm)

(* -- Market maker integration helpers -------- *)

let eth_perp =
  Future
    { underlying = "ETH"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let mm_default_config : Sibyl_trading.Market_maker.config =
  { gamma = 0.001; sigma = 0.50; k = 0.10; horizon_s = 3600.0
  ; max_position = 10; min_spread_cents = 1; skew_factor = 0.50
  ; instrument = btc_perp
  ; refresh_threshold_pct = 0.005
  ; adverse_threshold_bps = 30.0; adverse_eval_delay_s = 5.0
  ; adverse_spread_mult = 1.5
  }

let make_fill ~side ~price ~qty =
  { order_id = "test"; instrument = btc_perp; side; price_cents = price
  ; quantity = qty; timestamp = Time_ns.now (); fee_cents = 0 }

(* -- MM integration: creates two signals ----- *)

let test_mm_creates_two_signals () =
  let strat =
    Sibyl_trading.Market_maker.create_strategy ~config:mm_default_config ()
  in
  let ob = make_ob () in
  let signals = strat.on_tick [ ob ] None in
  Alcotest.(check int) "2 signals (bid + ask)" 2 (List.length signals)

(* -- MM integration: fill updates inventory --- *)

let test_mm_fill_updates_inventory () =
  (* Use higher gamma + larger inventory to make the shift visible in cents *)
  let config = { mm_default_config with gamma = 0.01; max_position = 20 } in
  let strat =
    Sibyl_trading.Market_maker.create_strategy ~config ()
  in
  let ob = make_ob () in
  (* First tick: get baseline signals *)
  let signals_before = strat.on_tick [ ob ] None in
  Alcotest.(check int) "2 signals before fill" 2 (List.length signals_before);
  (* Process several buy fills to build significant inventory *)
  for _ = 1 to 5 do
    strat.on_fill (make_fill ~side:Buy ~price:9500_00 ~qty:1)
  done;
  (* Next tick: bid should shift down due to long inventory *)
  let signals_after = strat.on_tick [ ob ] None in
  Alcotest.(check int) "still 2 signals" 2 (List.length signals_after);
  (* With positive inventory and high gamma, bid should be lower than before *)
  let bid_before =
    List.find_exn signals_before ~f:(fun s -> equal_side s.side Buy)
  in
  let bid_after =
    List.find_exn signals_after ~f:(fun s -> equal_side s.side Buy)
  in
  Alcotest.(check bool) "bid shifts after fill" true
    (bid_after.price_cents < bid_before.price_cents)

(* -- MM integration: max position one signal -- *)

let test_mm_at_max_position_one_signal () =
  let config = { mm_default_config with max_position = 3 } in
  let strat =
    Sibyl_trading.Market_maker.create_strategy ~config ()
  in
  let ob = make_ob () in
  (* Fill to max position *)
  for _ = 1 to 3 do
    ignore (strat.on_tick [ ob ] None : Sibyl_trading.Strategy_intf.signal list);
    strat.on_fill (make_fill ~side:Buy ~price:9500_00 ~qty:1)
  done;
  let signals = strat.on_tick [ ob ] None in
  Alcotest.(check int) "1 signal (sell only)" 1 (List.length signals);
  let signal = List.hd_exn signals in
  Alcotest.(check bool) "sell side" true (equal_side signal.side Sell)

(* -- MM integration: PIN pauses quoting ------- *)

let test_mm_pin_pauses_quoting () =
  let pin_model =
    Sibyl_risk.Pin_model.create
      ~config:{ window = 5; bucket_size = 2; pin_threshold = 0.30
              ; min_observations = 4 } ()
  in
  let strat =
    Sibyl_trading.Market_maker.create_strategy
      ~config:mm_default_config ~pin_model ()
  in
  let ob = make_ob () in
  (* Feed all-buy trades to push PIN high *)
  for i = 1 to 6 do
    let fill =
      { order_id = sprintf "pin-%d" i; instrument = btc_perp; side = Buy
      ; price_cents = 9510_00; quantity = 1; timestamp = Time_ns.now ()
      ; fee_cents = 0 }
    in
    strat.on_fill fill
  done;
  (* PIN should be high now — all buys *)
  let signals = strat.on_tick [ ob ] None in
  Alcotest.(check int) "paused — no signals" 0 (List.length signals)

(* -- MM integration: PIN resumes ------------- *)

let test_mm_pin_resumes () =
  let pin_model =
    Sibyl_risk.Pin_model.create
      ~config:{ window = 5; bucket_size = 2; pin_threshold = 0.80
              ; min_observations = 4 } ()
  in
  let strat =
    Sibyl_trading.Market_maker.create_strategy
      ~config:mm_default_config ~pin_model ()
  in
  let ob = make_ob () in
  (* First tick to set mid_price_cents so Lee-Ready classification works *)
  ignore (strat.on_tick [ ob ] None : Sibyl_trading.Strategy_intf.signal list);
  (* Feed balanced trades: alternate above and below mid (9505_00) *)
  for i = 1 to 8 do
    let side = if i mod 2 = 0 then Sell else Buy in
    (* Buy fills above mid classify as buys; sells below mid classify as sells *)
    let price = if equal_side side Buy then 9510_00 else 9490_00 in
    let fill =
      { order_id = sprintf "pin-%d" i; instrument = btc_perp; side
      ; price_cents = price; quantity = 1; timestamp = Time_ns.now ()
      ; fee_cents = 0 }
    in
    strat.on_fill fill
  done;
  (* Balanced flow → PIN should be ~0 → not paused *)
  let signals = strat.on_tick [ ob ] None in
  Alcotest.(check int) "resumed — 2 signals" 2 (List.length signals)

(* -- MM integration: adverse spread mult ------ *)

let test_mm_adverse_widens_spread () =
  let state =
    Sibyl_trading.Market_maker.create
      { mm_default_config with adverse_spread_mult = 2.0 }
  in
  (* Simulate evaluated adverse fills *)
  state.adverse_count <- 4;
  state.total_evaluated <- 10;
  (* 40% adverse > 30% threshold → multiplier should apply *)
  let mult = Sibyl_trading.Market_maker.spread_multiplier state in
  Alcotest.(check (float 0.01)) "spread mult 2.0" 2.0 mult

(* -- MM integration: snapshot restore --------- *)

let test_mm_snapshot_restore () =
  let state = Sibyl_trading.Market_maker.create mm_default_config in
  state.inventory <- 5;
  state.adverse_count <- 3;
  state.total_evaluated <- 10;
  let snap = Sibyl_trading.Market_maker.snapshot state in
  let state2 = Sibyl_trading.Market_maker.create mm_default_config in
  Sibyl_trading.Market_maker.restore state2 snap;
  Alcotest.(check int) "inventory restored" 5 state2.inventory;
  Alcotest.(check int) "adverse restored" 3 state2.adverse_count;
  Alcotest.(check int) "total_eval restored" 10 state2.total_evaluated

(* -- MM integration: config defaults ---------- *)

let test_mm_config_defaults () =
  let d = Sibyl_config.Schema.default_market_maker in
  Alcotest.(check (float 0.001)) "gamma" 0.001 d.gamma;
  Alcotest.(check (float 0.01)) "sigma" 0.50 d.sigma;
  Alcotest.(check (float 0.01)) "k" 0.10 d.k;
  Alcotest.(check (float 0.01)) "horizon_s" 3600.0 d.horizon_s;
  Alcotest.(check int) "max_position" 10 d.max_position;
  Alcotest.(check int) "min_spread_cents" 1 d.min_spread_cents;
  Alcotest.(check (float 0.01)) "skew_factor" 0.50 d.skew_factor;
  Alcotest.(check string) "mm_instrument" "BTC-PERPETUAL" d.mm_instrument;
  Alcotest.(check (float 0.001)) "refresh_threshold_pct" 0.005 d.refresh_threshold_pct;
  Alcotest.(check (float 0.01)) "adverse_threshold_bps" 30.0 d.adverse_threshold_bps;
  Alcotest.(check (float 0.01)) "adverse_eval_delay_s" 5.0 d.adverse_eval_delay_s;
  Alcotest.(check (float 0.01)) "adverse_spread_mult" 1.5 d.adverse_spread_mult

(* -- MM integration: PIN config defaults ------ *)

let test_pin_config_defaults () =
  let d = Sibyl_config.Schema.default_pin_model in
  Alcotest.(check int) "window" 50 d.window;
  Alcotest.(check int) "bucket_size" 20 d.bucket_size;
  Alcotest.(check (float 0.01)) "pin_threshold" 0.30 d.pin_threshold;
  Alcotest.(check int) "min_observations" 100 d.min_observations

(* -- MM integration: bid < ask ordering ------- *)

let test_mm_bid_ask_ordering () =
  let strat =
    Sibyl_trading.Market_maker.create_strategy ~config:mm_default_config ()
  in
  (* Test across several different orderbooks *)
  let test_ob bid ask =
    let ob =
      { instrument = btc_perp
      ; bids = [ { price_cents = bid; quantity = 100 } ]
      ; asks = [ { price_cents = ask; quantity = 100 } ]
      ; timestamp = Time_ns.now () }
    in
    let signals = strat.on_tick [ ob ] None in
    if List.length signals = 2 then begin
      let buy_s = List.find_exn signals ~f:(fun s -> equal_side s.side Buy) in
      let sell_s = List.find_exn signals ~f:(fun s -> equal_side s.side Sell) in
      Alcotest.(check bool) "bid < ask" true (buy_s.price_cents < sell_s.price_cents)
    end
  in
  test_ob 9500_00 9510_00;
  test_ob 5000_00 5010_00;
  test_ob 100000_00 100010_00

(* -- MM integration: spread floor ------------- *)

let test_mm_spread_floor () =
  let config = { mm_default_config with min_spread_cents = 100 } in
  let strat =
    Sibyl_trading.Market_maker.create_strategy ~config ()
  in
  let ob = make_ob () in
  let signals = strat.on_tick [ ob ] None in
  Alcotest.(check int) "2 signals" 2 (List.length signals);
  let buy_s = List.find_exn signals ~f:(fun s -> equal_side s.side Buy) in
  let sell_s = List.find_exn signals ~f:(fun s -> equal_side s.side Sell) in
  let spread = sell_s.price_cents - buy_s.price_cents in
  Alcotest.(check bool) "spread >= 100 cents" true (spread >= 100)

(* -- MM integration: zero inventory symmetric -- *)

let test_mm_zero_inventory_symmetric () =
  let strat =
    Sibyl_trading.Market_maker.create_strategy ~config:mm_default_config ()
  in
  let ob =
    { instrument = btc_perp
    ; bids = [ { price_cents = 10000_00; quantity = 100 } ]
    ; asks = [ { price_cents = 10010_00; quantity = 100 } ]
    ; timestamp = Time_ns.now () }
  in
  let signals = strat.on_tick [ ob ] None in
  Alcotest.(check int) "2 signals" 2 (List.length signals);
  let buy_s = List.find_exn signals ~f:(fun s -> equal_side s.side Buy) in
  let sell_s = List.find_exn signals ~f:(fun s -> equal_side s.side Sell) in
  (* At zero inventory with skew_factor, bid and ask should be equidistant *)
  let mid_cents = (10000_00 + 10010_00) / 2 in
  let bid_dist = mid_cents - buy_s.price_cents in
  let ask_dist = sell_s.price_cents - mid_cents in
  (* They should be very close (within 1 cent due to rounding) *)
  Alcotest.(check bool) "approximately symmetric" true (Int.abs (bid_dist - ask_dist) <= 1)

(* -- MM integration: strategy name ------------ *)

let test_mm_strategy_name () =
  let strat =
    Sibyl_trading.Market_maker.create_strategy ~config:mm_default_config ()
  in
  Alcotest.(check string) "name" "market_maker" strat.name

(* -- MM integration: wrong instrument ignored -- *)

let test_mm_wrong_instrument_ignored () =
  let strat =
    Sibyl_trading.Market_maker.create_strategy ~config:mm_default_config ()
  in
  (* Send ETH orderbook to a BTC market maker *)
  let ob =
    { instrument = eth_perp
    ; bids = [ { price_cents = 3500_00; quantity = 100 } ]
    ; asks = [ { price_cents = 3510_00; quantity = 100 } ]
    ; timestamp = Time_ns.now () }
  in
  let signals = strat.on_tick [ ob ] None in
  Alcotest.(check int) "no signals for wrong instrument" 0 (List.length signals)

(* -- MM integration: empty orderbook ---------- *)

let test_mm_empty_orderbook () =
  let strat =
    Sibyl_trading.Market_maker.create_strategy ~config:mm_default_config ()
  in
  let ob =
    { instrument = btc_perp
    ; bids = []; asks = []
    ; timestamp = Time_ns.now () }
  in
  let signals = strat.on_tick [ ob ] None in
  Alcotest.(check int) "no signals for empty OB" 0 (List.length signals)

(* -- Runner --------------------------------- *)

let () =
  Alcotest.run
    "trader_strategy"
    [ ( "kill_switch"
      , [ Alcotest.test_case "blocks" `Quick test_kill_switch_blocks
        ; Alcotest.test_case "corrupt_halt" `Quick (fun () -> test_ipc_halt_file "corrupt")
        ; Alcotest.test_case "unreadable_halt" `Quick (fun () -> test_ipc_halt_file "unreadable")
        ; Alcotest.test_case "dangling_halt" `Quick (fun () -> test_ipc_halt_file "dangling")
        ; Alcotest.test_case "already_killed_halt" `Quick (fun () -> test_ipc_halt_file "already_killed")
        ; Alcotest.test_case "missing_halt" `Quick (fun () -> test_ipc_halt_file "missing")
        ; Alcotest.test_case "valid_halt" `Quick (fun () -> test_ipc_halt_file "valid")
        ; Alcotest.test_case "clear_halt" `Quick (fun () -> test_ipc_halt_file "clear") ] )
    ; ( "risk"
      , [ Alcotest.test_case "violation_blocks" `Quick test_risk_violation_blocks ] )
    ; ( "normal"
      , [ Alcotest.test_case "cycle" `Quick test_normal_cycle
        ; Alcotest.test_case "checkpoint" `Quick test_checkpoint_callback
        ; Alcotest.test_case "fill_record" `Quick test_fill_record
        ] )
    ; ( "edge"
      , [ Alcotest.test_case "empty_instruments" `Quick test_empty_instruments
        ; Alcotest.test_case "multiple_instruments" `Quick test_multiple_instruments
        ] )
    ; ( "slicing"
      , [ Alcotest.test_case "small_no_slice" `Quick test_small_order_no_slice
        ; Alcotest.test_case "large_sliced" `Quick test_large_order_sliced
        ; Alcotest.test_case "drain" `Quick test_slices_drain
        ; Alcotest.test_case "kill_clears" `Quick test_kill_clears_slices
        ; Alcotest.test_case "replace_pending" `Quick test_new_signal_replaces_pending
        ] )
    ; ( "strategy_record"
      , [ Alcotest.test_case "delta_hedge" `Quick test_delta_hedge_strategy_record
        ; Alcotest.test_case "vol_arb" `Quick test_vol_arb_strategy_record
        ] )
    ; ( "integration"
      , [ Alcotest.test_case "twap" `Quick test_twap_dispatch
        ; Alcotest.test_case "vwap" `Quick test_vwap_dispatch
        ; Alcotest.test_case "kyle_lambda" `Quick test_kyle_lambda_integration
        ; Alcotest.test_case "propagator" `Quick test_propagator_integration
        ; Alcotest.test_case "feed_metrics" `Quick test_feed_metrics_integration
        ] )
    ; ( "market_maker_integration"
      , [ Alcotest.test_case "creates_two_signals" `Quick test_mm_creates_two_signals
        ; Alcotest.test_case "fill_updates_inventory" `Quick test_mm_fill_updates_inventory
        ; Alcotest.test_case "max_position_one_signal" `Quick test_mm_at_max_position_one_signal
        ; Alcotest.test_case "pin_pauses_quoting" `Quick test_mm_pin_pauses_quoting
        ; Alcotest.test_case "pin_resumes" `Quick test_mm_pin_resumes
        ; Alcotest.test_case "adverse_widens_spread" `Quick test_mm_adverse_widens_spread
        ; Alcotest.test_case "snapshot_restore" `Quick test_mm_snapshot_restore
        ; Alcotest.test_case "config_defaults" `Quick test_mm_config_defaults
        ; Alcotest.test_case "pin_config_defaults" `Quick test_pin_config_defaults
        ; Alcotest.test_case "bid_ask_ordering" `Quick test_mm_bid_ask_ordering
        ; Alcotest.test_case "spread_floor" `Quick test_mm_spread_floor
        ; Alcotest.test_case "zero_inventory_symmetric" `Quick test_mm_zero_inventory_symmetric
        ; Alcotest.test_case "strategy_name" `Quick test_mm_strategy_name
        ; Alcotest.test_case "wrong_instrument_ignored" `Quick test_mm_wrong_instrument_ignored
        ; Alcotest.test_case "empty_orderbook" `Quick test_mm_empty_orderbook
        ] )
    ]
