(** Tests for graceful shutdown, stale order cancel, and shutdown logging. *)

open! Core
open! Async
open Sibyl_contract.Instrument
open Sibyl_trading

let run_async f = Thread_safe.block_on_async_exn f

let tmp_dir = "/tmp/sibyl_dx_test_shutdown"

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

module PaperTrader = Trader.Make(Sibyl_exchange.Paper)

let make_ob () =
  { instrument = btc_perp
  ; bids = [ { price_cents = 9500_00; quantity = 100 } ]
  ; asks = [ { price_cents = 9510_00; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

(* Same isolation guards as test_log.ml — wipe stale files in setup
   and use a monotonic counter so paths never collide. CI was hitting
   ``Junk after end of JSON value`` because Log.create opens with
   append:true and a stale test_*.jsonl from a previous run was
   prepending content the parser couldn't handle. *)
let counter = ref 0

let setup () =
  Core_unix.mkdir_p tmp_dir;
  (try
     Stdlib.Sys.readdir tmp_dir
     |> Array.iter ~f:(fun name ->
       if String.is_prefix name ~prefix:"test_"
       then
         try Stdlib.Sys.remove (Filename.concat tmp_dir name) with _ -> ())
   with _ -> ())

let test_path () =
  Int.incr counter;
  sprintf "%s/test_%d" tmp_dir !counter

(* ══════════════════════════════════════════════════════════
   Group 1: cancel_all_open (3 tests)
   ══════════════════════════════════════════════════════════ *)

(* Test 1: cancel_all_empty — no in-flight → 0 cancelled *)
let test_cancel_all_empty () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let ot = Order_tracker.create () in
    let%bind (count, errs) = PaperTrader.cancel_all_open state ~order_tracker:ot in
    Alcotest.(check int) "0 cancelled" 0 count;
    Alcotest.(check int) "0 errors" 0 (List.length errs);
    return ())

(* Test 2: cancel_all_inflight — 3 submitted → all cancelled *)
let test_cancel_all_inflight () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let ot = Order_tracker.create () in
    (* Place 3 orders so Paper knows their IDs *)
    let order1 = { id = ""; instrument = btc_perp; side = Buy
                 ; price_cents = 9510_00; quantity = 1; filled_quantity = 0
                 ; status = Pending; created_at = Time_ns.now () } in
    let%bind r1 = Sibyl_exchange.Paper.place_order conn order1 in
    let%bind r2 = Sibyl_exchange.Paper.place_order conn order1 in
    let%bind r3 = Sibyl_exchange.Paper.place_order conn order1 in
    let id1 = (Result.ok_exn r1).id in
    let id2 = (Result.ok_exn r2).id in
    let id3 = (Result.ok_exn r3).id in
    (* Register them as Submitted in tracker *)
    Order_tracker.submit ot ~order_id:id1 ~instrument:btc_perp ~side:Buy
      ~price_cents:9510_00 ~quantity:1 ~reason:"t1";
    Order_tracker.submit ot ~order_id:id2 ~instrument:btc_perp ~side:Buy
      ~price_cents:9510_00 ~quantity:1 ~reason:"t2";
    Order_tracker.submit ot ~order_id:id3 ~instrument:btc_perp ~side:Buy
      ~price_cents:9510_00 ~quantity:1 ~reason:"t3";
    let%bind (count, errs) = PaperTrader.cancel_all_open state ~order_tracker:ot in
    Alcotest.(check int) "3 cancelled" 3 count;
    Alcotest.(check int) "0 errors" 0 (List.length errs);
    Alcotest.(check int) "0 in-flight" 0 (Order_tracker.in_flight_count ot);
    return ())

(* Test 3: cancel_partial_failure — 1 unknown ID → error, others succeed *)
let test_cancel_partial_failure () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let ot = Order_tracker.create () in
    (* Place one real order *)
    let order1 = { id = ""; instrument = btc_perp; side = Buy
                 ; price_cents = 9510_00; quantity = 1; filled_quantity = 0
                 ; status = Pending; created_at = Time_ns.now () } in
    let%bind r1 = Sibyl_exchange.Paper.place_order conn order1 in
    let real_id = (Result.ok_exn r1).id in
    (* Submit real + fake in tracker *)
    Order_tracker.submit ot ~order_id:real_id ~instrument:btc_perp ~side:Buy
      ~price_cents:9510_00 ~quantity:1 ~reason:"real";
    Order_tracker.submit ot ~order_id:"NONEXISTENT" ~instrument:btc_perp ~side:Buy
      ~price_cents:9510_00 ~quantity:1 ~reason:"fake";
    let%bind (count, errs) = PaperTrader.cancel_all_open state ~order_tracker:ot in
    Alcotest.(check int) "1 cancelled" 1 count;
    Alcotest.(check int) "1 error" 1 (List.length errs);
    Alcotest.(check bool) "error mentions NONEXISTENT" true
      (String.is_substring (List.hd_exn errs) ~substring:"NONEXISTENT");
    return ())

(* ══════════════════════════════════════════════════════════
   Group 2: graceful_shutdown (3 tests)
   ══════════════════════════════════════════════════════════ *)

(* Test 4: full shutdown sequence — checkpoint exists, halt written *)
let test_full_shutdown_sequence () =
  run_async (fun () ->
    setup ();
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    state.cycle_count <- 10;
    state.total_orders <- 5;
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let ot = Order_tracker.create () in
    let bridge = Sibyl_ipc.Bridge.create ~base_dir:(test_path () ^ "_ipc") () in
    let ckpt_path = test_path () ^ "_ckpt.json" in
    let log_path = test_path () ^ ".jsonl" in
    let logger = Sibyl_trading.Log.create ~min_level:Debug ~path:log_path () in
    let%bind () = PaperTrader.graceful_shutdown state ~owner:"test"
      ~kill_switch ~order_tracker:(Some ot) ~bridge:(Some bridge)
      ~checkpoint_path:ckpt_path ~logger:(Some logger) ~reason:"test stop" ()
    in
    Sibyl_trading.Log.close logger;
    (* Checkpoint exists *)
    Alcotest.(check bool) "checkpoint exists" true
      (Sys_unix.file_exists_exn ckpt_path);
    (* Halt sentinel exists *)
    (match Sibyl_ipc.Bridge.read_halt bridge with
     | Ok (Some h) ->
       Alcotest.(check bool) "halted" true h.halted;
       Alcotest.(check bool) "reason contains shutdown" true
         (String.is_substring h.reason ~substring:"shutdown")
     | _ -> Alcotest.fail "halt sentinel not found");
    (* State stopped *)
    Alcotest.(check bool) "running=false" false state.running;
    return ())

(* Test 5: shutdown_no_bridge — no IPC → no crash *)
let test_shutdown_no_bridge () =
  run_async (fun () ->
    setup ();
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let ckpt_path = test_path () ^ "_ckpt.json" in
    let%bind () = PaperTrader.graceful_shutdown state ~owner:"test"
      ~kill_switch ~order_tracker:None ~bridge:None
      ~checkpoint_path:ckpt_path ~logger:None ~reason:"no bridge" ()
    in
    Alcotest.(check bool) "running=false" false state.running;
    Alcotest.(check bool) "checkpoint exists" true
      (Sys_unix.file_exists_exn ckpt_path);
    return ())

(* Test 6: shutdown_empty_portfolio — no positions → still checkpoints *)
let test_shutdown_empty_portfolio () =
  run_async (fun () ->
    setup ();
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let ckpt_path = test_path () ^ "_ckpt.json" in
    let%bind () = PaperTrader.graceful_shutdown state ~owner:"test"
      ~kill_switch ~order_tracker:None ~bridge:None
      ~checkpoint_path:ckpt_path ~logger:None ~reason:"empty" ()
    in
    (* Load checkpoint and verify 0 positions *)
    (match Checkpoint.load ~path:ckpt_path with
     | Ok (Some ckpt) ->
       Alcotest.(check int) "0 positions" 0 (List.length ckpt.positions)
     | _ -> Alcotest.fail "checkpoint not loadable");
    return ())

(* ══════════════════════════════════════════════════════════
   Group 3: stale cancel wired (2 tests)
   ══════════════════════════════════════════════════════════ *)

(* Test 7: stale_cancel_wired — stale order → exchange cancel called *)
let test_stale_cancel_wired () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    (* Create tracker with 0s threshold so order is immediately stale *)
    let config = { Order_tracker.stale_threshold_s = 0.0; max_tracked = 500 } in
    let ot = Order_tracker.create ~config () in
    (* Place order so Paper knows the ID *)
    let order1 = { id = ""; instrument = btc_perp; side = Buy
                 ; price_cents = 9510_00; quantity = 1; filled_quantity = 0
                 ; status = Pending; created_at = Time_ns.now () } in
    let%bind r1 = Sibyl_exchange.Paper.place_order conn order1 in
    let real_id = (Result.ok_exn r1).id in
    (* Submit in tracker *)
    Order_tracker.submit ot ~order_id:real_id ~instrument:btc_perp ~side:Buy
      ~price_cents:9510_00 ~quantity:1 ~reason:"test";
    let strategy = Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ _regime -> [])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let%bind _result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~order_tracker:ot ()
    in
    (* sweep_stale transitions Submitted→Stale, then exchange cancel prevents fill *)
    Alcotest.(check int) "0 in-flight" 0 (Order_tracker.in_flight_count ot);
    Alcotest.(check int) "1 stale" 1 ot.total_stale;
    return ())

(* Test 8: stale_cancel_error — cancel unknown → error collected, not crash *)
let test_stale_cancel_error () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let config = { Order_tracker.stale_threshold_s = 0.0; max_tracked = 500 } in
    let ot = Order_tracker.create ~config () in
    (* Submit a FAKE order ID that Paper doesn't know about *)
    Order_tracker.submit ot ~order_id:"FAKE-999" ~instrument:btc_perp ~side:Buy
      ~price_cents:9510_00 ~quantity:1 ~reason:"fake";
    let strategy = Strategy_intf.
      { name = "test"
      ; on_tick = (fun _ _regime -> [])
      ; on_fill = (fun _ -> ())
      ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
      ; get_vol_arb_status = None
      } in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~order_tracker:ot ()
    in
    (* Should have error but not crash *)
    Alcotest.(check bool) "has cancel error" true
      (List.exists result.errors ~f:(fun e ->
         String.is_substring e ~substring:"cancel stale"));
    return ())

(* ══════════════════════════════════════════════════════════
   Group 3b: flatten_positions asset-class scoping (issue #1545)

   The shutdown flatten on the shared Alpaca paper account must NEVER close
   a position belonging to another sleeve (e.g. the Python equities book's
   "us_equity" holdings). [flatten_positions] takes an optional
   [?fetch_with_class] — when supplied it filters positions through
   [Preflight.flattenable_asset_class] (allowlist: "us_option" only) before
   generating any closing order; when omitted (the Deribit/Kalshi/Paper
   dedicated-account venues) it flattens everything, unchanged.
   ══════════════════════════════════════════════════════════ *)

let equity_pos : position =
  { instrument =
      Future
        { underlying = "NVDA"; expiry = Perpetual
        ; multiplier = 1; tick_size_cents = 1; exchange = Alpaca }
  ; quantity = 3
  ; avg_price_cents = 150_00
  ; unrealized_pnl_cents = 0
  }

let option_pos : position =
  { instrument =
      Option
        { underlying = "SPY"; strike_cents = 500_00
        ; option_type = Call; style = American
        ; expiry = Date.of_string "2026-12-19"
        ; multiplier = 100; exchange = Alpaca }
  ; quantity = 1
  ; avg_price_cents = 300_00
  ; unrealized_pnl_cents = 0
  }

(* Test 13: scoped flatten skips the us_equity position, closes the
   us_option one. *)
let test_flatten_scoped_skips_non_option () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let fetch_with_class () =
      return (Ok [ (equity_pos, Some "us_equity"); (option_pos, Some "us_option") ])
    in
    Alcotest.(check int) "0 orders before flatten" 0 state.total_orders;
    let%bind () =
      PaperTrader.flatten_positions state ~owner:"test" ~kill_switch ~fetch_with_class
    in
    Alcotest.(check int) "exactly 1 order (option only)" 1 state.total_orders;
    return ())

(* Test 14: regression — no ?fetch_with_class -> still flattens everything
   (Deribit/Kalshi/Paper dedicated-account venues are unaffected). *)
let test_flatten_unscoped_flattens_everything () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let order1 = { id = ""; instrument = btc_perp; side = Buy
                 ; price_cents = 9510_00; quantity = 2; filled_quantity = 0
                 ; status = Pending; created_at = Time_ns.now () } in
    let%bind _r1 = Sibyl_exchange.Paper.place_order conn order1 in
    Alcotest.(check int) "0 orders before flatten" 0 state.total_orders;
    let%bind () = PaperTrader.flatten_positions state ~owner:"test" ~kill_switch in
    Alcotest.(check int) "1 order after flatten (unscoped)" 1 state.total_orders;
    let%bind pos_result = Sibyl_exchange.Paper.get_positions conn in
    let positions = Result.ok_exn pos_result in
    Alcotest.(check bool) "position flattened" true
      (List.for_all positions ~f:(fun p -> p.quantity = 0));
    return ())

(* Test 15: graceful_shutdown forwards ~fetch_with_class through to
   flatten_positions. A spy closure sets a bool ref and returns a small Ok
   list; asserting it was invoked guards against a future refactor silently
   dropping the pass-through inside graceful_shutdown (the existing
   graceful_shutdown tests only exercise arity, never that the argument
   actually reaches flatten_positions). *)
let test_shutdown_forwards_fetch_with_class () =
  run_async (fun () ->
    setup ();
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let ckpt_path = test_path () ^ "_ckpt.json" in
    let spy_called = ref false in
    let fetch_with_class () =
      spy_called := true;
      return (Ok [ (option_pos, Some "us_option") ])
    in
    let%bind () = PaperTrader.graceful_shutdown state ~owner:"test"
      ~kill_switch ~order_tracker:None ~bridge:None
      ~checkpoint_path:ckpt_path ~logger:None ~reason:"spy" ~fetch_with_class ()
    in
    Alcotest.(check bool) "fetch_with_class spy invoked" true !spy_called;
    return ())

(* ══════════════════════════════════════════════════════════
   Group 4: log_shutdown + log_event (4 tests)
   ══════════════════════════════════════════════════════════ *)

(* Test 9: log_shutdown_format — JSON has required keys *)
let test_log_shutdown_format () =
  setup ();
  let path = test_path () ^ ".jsonl" in
  let logger = Sibyl_trading.Log.create ~min_level:Debug ~path () in
  Sibyl_trading.Log.log_shutdown logger ~reason:"test" ~orders_cancelled:3
    ~positions_at_shutdown:2 ~final_equity_cents:100_000
    ~total_cycles:50 ~total_orders:20 ~errors:[];
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string (String.strip content) in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "event" "shutdown" (json |> member "event" |> to_string);
  Alcotest.(check string) "reason" "test" (json |> member "reason" |> to_string);
  Alcotest.(check int) "cancelled" 3 (json |> member "orders_cancelled" |> to_int);
  Alcotest.(check int) "positions" 2
    (json |> member "positions_at_shutdown" |> to_int);
  Alcotest.(check string) "level" "info" (json |> member "level" |> to_string);
  (* timestamp present *)
  let _ts = json |> member "timestamp" |> to_string in
  ()

(* Test 10: log_event_generic — custom fields → correct JSON *)
let test_log_event_generic () =
  setup ();
  let path = test_path () ^ ".jsonl" in
  let logger = Sibyl_trading.Log.create ~min_level:Debug ~path () in
  Sibyl_trading.Log.log_event logger ~level:Info ~event:"preflight"
    ~fields:[ "check", `String "balance"
            ; "passed", `Bool true
            ; "latency_ms", `Float 42.5 ];
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string (String.strip content) in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "event" "preflight" (json |> member "event" |> to_string);
  Alcotest.(check string) "check" "balance" (json |> member "check" |> to_string);
  Alcotest.(check bool) "passed" true (json |> member "passed" |> to_bool);
  Alcotest.(check (float 0.01)) "latency" 42.5
    (json |> member "latency_ms" |> to_float)

(* Test 11: log_shutdown_errors — errors appear in log *)
let test_log_shutdown_errors () =
  setup ();
  let path = test_path () ^ ".jsonl" in
  let logger = Sibyl_trading.Log.create ~min_level:Debug ~path () in
  Sibyl_trading.Log.log_shutdown logger ~reason:"err test" ~orders_cancelled:0
    ~positions_at_shutdown:0 ~final_equity_cents:0
    ~total_cycles:0 ~total_orders:0
    ~errors:["cancel failed: timeout"; "checkpoint write failed"];
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string (String.strip content) in
  let open Yojson.Safe.Util in
  let errs = json |> member "errors" |> to_list |> List.map ~f:to_string in
  Alcotest.(check int) "2 errors" 2 (List.length errs);
  Alcotest.(check bool) "has cancel error" true
    (List.exists errs ~f:(fun e -> String.is_substring e ~substring:"cancel failed"))

(* Test 12: log_event_level_filter — debug event with min_level=Info → not logged *)
let test_log_event_level_filter () =
  setup ();
  let path = test_path () ^ ".jsonl" in
  let logger = Sibyl_trading.Log.create ~min_level:Info ~path () in
  Sibyl_trading.Log.log_event logger ~level:Debug ~event:"debug_only"
    ~fields:[ "x", `Int 1 ];
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let lines = String.split_lines content
    |> List.filter ~f:(fun l -> not (String.is_empty l)) in
  Alcotest.(check int) "nothing logged" 0 (List.length lines)

let test_shutdown_preserves_risk_halt () =
  run_async (fun () ->
    let base_dir = Core_unix.mkdtemp
      (Filename.concat (Stdlib.Filename.get_temp_dir_name ()) "sibyl_halt_restart_") in
    let path = Filename.concat base_dir "checkpoint.json" in
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let config = { Sibyl_risk.Kill_switch.default_config with max_daily_loss_pct = 0.99 } in
    let kill_switch = Sibyl_risk.Kill_switch.create ~initial_equity_cents:10000 ~config () in
    ignore (Sibyl_risk.Kill_switch.update_equity kill_switch ~current_equity_cents:7000);
    let original_reason = Sibyl_risk.Kill_switch.reason kill_switch in
    Alcotest.(check bool) "actual drawdown trigger" true
      (String.is_substring (Option.value_exn original_reason) ~substring:"drawdown");
    let%bind () = PaperTrader.graceful_shutdown state ~owner:"test"
      ~kill_switch ~order_tracker:None ~bridge:None ~checkpoint_path:path
      ~logger:None ~reason:"user shutdown" () in
    let ckpt = Option.value_exn (Result.ok_or_failwith (Checkpoint.load ~path)) in
    let restored = Sibyl_risk.Kill_switch.create_simple () in
    Option.iter ckpt.kill_switch_state ~f:(Sibyl_risk.Kill_switch.restore_state restored);
    Alcotest.(check bool) "risk stop survives graceful restart" true
      (Sibyl_risk.Kill_switch.is_killed restored);
    Alcotest.(check (option string)) "original cause" original_reason
      (Sibyl_risk.Kill_switch.reason restored);
    let tick_called = ref false in
    let strategy = Strategy_intf.{name="restart-test";
      on_tick=(fun _ _ -> tick_called:=true; []);on_fill=(fun _ -> ());
      portfolio_greeks=(fun () -> Sibyl_contract.Greeks.zero);get_vol_arb_status=None} in
    let%bind cycle = PaperTrader.run_strategy_cycle state ~instruments:[] ~strategy
      ~kill_switch:restored ~risk_limits:Sibyl_risk.Greeks_risk.default_limits () in
    Alcotest.(check bool) "restart did not enter strategy" false !tick_called;
    Alcotest.(check int) "restart orders" 0 cycle.orders_placed;
    return ())

(* ══════════════════════════════════════════════════════════ *)

let () =
  Alcotest.run
    "shutdown"
    [ ( "cancel_all"
      , [ Alcotest.test_case "empty" `Quick test_cancel_all_empty
        ; Alcotest.test_case "inflight" `Quick test_cancel_all_inflight
        ; Alcotest.test_case "partial_failure" `Quick test_cancel_partial_failure
        ] )
    ; ( "graceful_shutdown"
      , [ Alcotest.test_case "risk_halt_restart" `Quick test_shutdown_preserves_risk_halt
        ; Alcotest.test_case "full_sequence" `Quick test_full_shutdown_sequence
        ; Alcotest.test_case "no_bridge" `Quick test_shutdown_no_bridge
        ; Alcotest.test_case "empty_portfolio" `Quick test_shutdown_empty_portfolio
        ] )
    ; ( "stale_cancel"
      , [ Alcotest.test_case "wired" `Quick test_stale_cancel_wired
        ; Alcotest.test_case "error" `Quick test_stale_cancel_error
        ] )
    ; ( "flatten_scope"
      , [ Alcotest.test_case "scoped_skips_non_option" `Quick
            test_flatten_scoped_skips_non_option
        ; Alcotest.test_case "unscoped_flattens_everything" `Quick
            test_flatten_unscoped_flattens_everything
        ; Alcotest.test_case "shutdown_forwards_fetch_with_class" `Quick
            test_shutdown_forwards_fetch_with_class
        ] )
    ; ( "log"
      , [ Alcotest.test_case "shutdown_format" `Quick test_log_shutdown_format
        ; Alcotest.test_case "event_generic" `Quick test_log_event_generic
        ; Alcotest.test_case "shutdown_errors" `Quick test_log_shutdown_errors
        ; Alcotest.test_case "level_filter" `Quick test_log_event_level_filter
        ] )
    ]
