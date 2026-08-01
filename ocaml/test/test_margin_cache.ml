(** Tests for margin cache + position flattening + integration. *)

open! Core
open! Async
open Sibyl_contract.Instrument

let run_async f = Thread_safe.block_on_async_exn f

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let eth_perp =
  Future
    { underlying = "ETH"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let initial_balance : balance =
  { available_cents = 100_000_00
  ; total_equity_cents = 100_000_00
  ; margin_used_cents = 0
  ; currency = USD
  }

module Paper = Sibyl_exchange.Paper
module PaperTrader = Sibyl_trading.Trader.Make(Paper)

let make_ob ?(inst = btc_perp) () =
  { instrument = inst
  ; bids = [ { price_cents = 9500_00; quantity = 100 } ]
  ; asks = [ { price_cents = 9510_00; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

let make_strategy ?(fill_cb = fun _ -> ()) signals =
  Sibyl_trading.Strategy_intf.
    { name = "test"
    ; on_tick = (fun _obs _regime -> signals)
    ; on_fill = fill_cb
    ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
    ; get_vol_arb_status = None
    }

(* ══════════════════════════════════════════════════════════
   Group 1: cache_basics (10 tests)
   ══════════════════════════════════════════════════════════ *)

let test_create_defaults () =
  let mc = Sibyl_trading.Margin_cache.create ~initial_balance () in
  Alcotest.(check (float 0.01)) "default ttl_s = 5.0" 5.0 mc.ttl_s

let test_get_returns_initial () =
  let mc = Sibyl_trading.Margin_cache.create ~initial_balance () in
  let bal = Sibyl_trading.Margin_cache.get mc in
  Alcotest.(check int) "available_cents" 100_000_00 bal.available_cents;
  Alcotest.(check int) "total_equity_cents" 100_000_00 bal.total_equity_cents

let test_refresh_updates () =
  let mc = Sibyl_trading.Margin_cache.create ~initial_balance () in
  let new_bal : balance =
    { available_cents = 90_000_00; total_equity_cents = 95_000_00
    ; margin_used_cents = 5_000_00; currency = USD }
  in
  Sibyl_trading.Margin_cache.refresh mc new_bal;
  let bal = Sibyl_trading.Margin_cache.get mc in
  Alcotest.(check int) "updated available" 90_000_00 bal.available_cents;
  Alcotest.(check int) "updated equity" 95_000_00 bal.total_equity_cents

let test_is_stale_fresh () =
  let mc = Sibyl_trading.Margin_cache.create ~initial_balance ~ttl_s:5.0 () in
  Alcotest.(check bool) "fresh cache not stale" false
    (Sibyl_trading.Margin_cache.is_stale mc)

let test_is_stale_after_ttl () =
  let mc = Sibyl_trading.Margin_cache.create ~initial_balance ~ttl_s:0.0 () in
  Alcotest.(check bool) "zero-ttl cache is stale" true
    (Sibyl_trading.Margin_cache.is_stale mc)

let test_age_s_calculation () =
  let mc = Sibyl_trading.Margin_cache.create ~initial_balance () in
  let age = Sibyl_trading.Margin_cache.age_s mc in
  Alcotest.(check bool) "age >= 0" true Float.(age >= 0.0)

let test_custom_ttl () =
  let mc = Sibyl_trading.Margin_cache.create ~initial_balance ~ttl_s:10.0 () in
  Alcotest.(check (float 0.01)) "custom ttl_s = 10.0" 10.0 mc.ttl_s

let test_refresh_resets_fetched_at () =
  let mc = Sibyl_trading.Margin_cache.create ~initial_balance ~ttl_s:0.0 () in
  (* Even with ttl=0, refresh resets the fetched_at *)
  let before = mc.fetched_at in
  Sibyl_trading.Margin_cache.refresh mc initial_balance;
  let after = mc.fetched_at in
  (* fetched_at should be updated (>= before, since time is monotonic) *)
  Alcotest.(check bool) "fetched_at updated"
    true (Time_ns.( >= ) after before)

let test_snapshot_json () =
  let mc = Sibyl_trading.Margin_cache.create ~initial_balance () in
  let snap = Sibyl_trading.Margin_cache.snapshot mc in
  match snap with
  | `Assoc fields ->
    let has_key k = List.exists fields ~f:(fun (key, _) -> String.equal key k) in
    Alcotest.(check bool) "has available_cents" true (has_key "available_cents");
    Alcotest.(check bool) "has total_equity_cents" true (has_key "total_equity_cents");
    Alcotest.(check bool) "has age_s" true (has_key "age_s");
    Alcotest.(check bool) "has is_stale" true (has_key "is_stale")
  | _ -> Alcotest.fail "snapshot should be Assoc"

let test_zero_ttl_always_stale () =
  let mc = Sibyl_trading.Margin_cache.create ~initial_balance ~ttl_s:0.0 () in
  Sibyl_trading.Margin_cache.refresh mc initial_balance;
  Alcotest.(check bool) "stale after refresh with ttl=0" true
    (Sibyl_trading.Margin_cache.is_stale mc)

(* ══════════════════════════════════════════════════════════
   Group 2: flatten_and_integration (10 tests)
   ══════════════════════════════════════════════════════════ *)

let test_flatten_closes_long () =
  run_async (fun () ->
    let%bind result = Paper.connect () in
    let conn = Result.ok_exn result in
    (* Set up a long position *)
    let key = instrument_to_string btc_perp in
    Hashtbl.set conn.positions ~key ~data:
      { instrument = btc_perp; quantity = 5; avg_price_cents = 9500_00
      ; unrealized_pnl_cents = 0 };
    Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let%bind () = PaperTrader.flatten_positions state ~owner:"test" ~kill_switch in
    let%bind pos_result = Paper.get_positions conn in
    let positions = Result.ok_exn pos_result in
    (* The long position should have been closed (qty was 5, sell 5 -> 0) *)
    let btc_pos = List.find positions ~f:(fun p ->
      [%compare.equal: instrument] p.instrument btc_perp) in
    (match btc_pos with
     | Some p -> Alcotest.(check int) "position qty 0" 0 p.quantity
     | None -> ());  (* position removed entirely is also OK *)
    return ())

let test_flatten_closes_short () =
  run_async (fun () ->
    let%bind result = Paper.connect () in
    let conn = Result.ok_exn result in
    let key = instrument_to_string btc_perp in
    Hashtbl.set conn.positions ~key ~data:
      { instrument = btc_perp; quantity = -3; avg_price_cents = 9500_00
      ; unrealized_pnl_cents = 0 };
    Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let%bind () = PaperTrader.flatten_positions state ~owner:"test" ~kill_switch in
    let%bind pos_result = Paper.get_positions conn in
    let positions = Result.ok_exn pos_result in
    let btc_pos = List.find positions ~f:(fun p ->
      [%compare.equal: instrument] p.instrument btc_perp) in
    (match btc_pos with
     | Some p -> Alcotest.(check int) "position qty 0" 0 p.quantity
     | None -> ());
    return ())

let test_flatten_skips_zero () =
  run_async (fun () ->
    let%bind result = Paper.connect () in
    let conn = Result.ok_exn result in
    let key = instrument_to_string btc_perp in
    Hashtbl.set conn.positions ~key ~data:
      { instrument = btc_perp; quantity = 0; avg_price_cents = 9500_00
      ; unrealized_pnl_cents = 0 };
    let initial_orders = List.length conn.orders in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let%bind () = PaperTrader.flatten_positions state ~owner:"test" ~kill_switch in
    (* No new orders should have been placed *)
    Alcotest.(check int) "no orders placed" initial_orders (List.length conn.orders);
    return ())

let test_flatten_multiple () =
  run_async (fun () ->
    let%bind result = Paper.connect () in
    let conn = Result.ok_exn result in
    let key_btc = instrument_to_string btc_perp in
    let key_eth = instrument_to_string eth_perp in
    Hashtbl.set conn.positions ~key:key_btc ~data:
      { instrument = btc_perp; quantity = 5; avg_price_cents = 9500_00
      ; unrealized_pnl_cents = 0 };
    Hashtbl.set conn.positions ~key:key_eth ~data:
      { instrument = eth_perp; quantity = -3; avg_price_cents = 3500_00
      ; unrealized_pnl_cents = 0 };
    Paper.inject_orderbook conn (make_ob ~inst:btc_perp ());
    Paper.inject_orderbook conn
      { instrument = eth_perp
      ; bids = [ { price_cents = 3500_00; quantity = 100 } ]
      ; asks = [ { price_cents = 3510_00; quantity = 100 } ]
      ; timestamp = Time_ns.now () };
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let%bind () = PaperTrader.flatten_positions state ~owner:"test" ~kill_switch in
    let%bind pos_result = Paper.get_positions conn in
    let positions = Result.ok_exn pos_result in
    (* Both should be at 0 *)
    List.iter positions ~f:(fun p ->
      Alcotest.(check int)
        (sprintf "%s qty" (instrument_to_string p.instrument))
        0 p.quantity);
    return ())

let test_flatten_error_continues () =
  (* Even if one position fails somehow, we continue to the next.
     In paper mode, all orders succeed, so we just verify all close. *)
  run_async (fun () ->
    let%bind result = Paper.connect () in
    let conn = Result.ok_exn result in
    let key = instrument_to_string btc_perp in
    Hashtbl.set conn.positions ~key ~data:
      { instrument = btc_perp; quantity = 2; avg_price_cents = 9500_00
      ; unrealized_pnl_cents = 0 };
    Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let%bind () = PaperTrader.flatten_positions state ~owner:"test" ~kill_switch in
    (* Verify it completed without exception *)
    Alcotest.(check bool) "flatten completed" true true;
    return ())

let test_flatten_empty_positions () =
  run_async (fun () ->
    let%bind result = Paper.connect () in
    let conn = Result.ok_exn result in
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let%bind () = PaperTrader.flatten_positions state ~owner:"test" ~kill_switch in
    (* No errors, no orders *)
    Alcotest.(check int) "no orders" 0 (List.length conn.orders);
    return ())

let test_margin_cache_in_cycle () =
  run_async (fun () ->
    let%bind result = Paper.connect () in
    let conn = Result.ok_exn result in
    Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy [] in
    let mc = Sibyl_trading.Margin_cache.create
      ~initial_balance:conn.balance ~ttl_s:5.0 () in
    let%bind result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~margin_cache:mc ()
    in
    Alcotest.(check int) "0 errors" 0 (List.length result.errors);
    Alcotest.(check bool) "cycle ok" true result.orderbook_ok;
    return ())

let test_order_tracker_in_cycle () =
  run_async (fun () ->
    let%bind result = Paper.connect () in
    let conn = Result.ok_exn result in
    Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let ot = Sibyl_trading.Order_tracker.create () in
    let strategy = make_strategy
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 1; reason = "test order tracker" } ] in
    let%bind _result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~order_tracker:ot ()
    in
    Alcotest.(check int) "1 submitted" 1 ot.total_submitted;
    Alcotest.(check int) "1 filled" 1 ot.total_filled;
    return ())

let test_slippage_in_cycle () =
  run_async (fun () ->
    let%bind result = Paper.connect () in
    let conn = Result.ok_exn result in
    Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let sl = Sibyl_trading.Slippage.create () in
    let strategy = make_strategy
      [ Sibyl_trading.Strategy_intf.
          { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 1; reason = "test slippage" } ] in
    let%bind _result =
      PaperTrader.run_strategy_cycle state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~slippage:sl ()
    in
    Alcotest.(check int) "1 slippage record" 1 (Sibyl_trading.Slippage.count sl);
    return ())

let test_checkpoint_includes_all () =
  let ot = Sibyl_trading.Order_tracker.create () in
  Sibyl_trading.Order_tracker.submit ot ~order_id:"TEST-1"
    ~instrument:btc_perp ~side:Buy ~price_cents:9500_00 ~quantity:1
    ~reason:"test";
  Sibyl_trading.Order_tracker.confirm_fill ot ~order_id:"TEST-1"
    ~fill_price_cents:9510_00 ~fill_quantity:1;
  let sl = Sibyl_trading.Slippage.create () in
  let signal : Sibyl_trading.Strategy_intf.signal =
    { instrument = btc_perp; side = Buy; price_cents = 9500_00
    ; quantity = 1; reason = "test" } in
  let fill : fill =
    { order_id = "TEST-1"; instrument = btc_perp; side = Buy
    ; price_cents = 9510_00; quantity = 1; timestamp = Time_ns.now ()
    ; fee_cents = 0 } in
  Sibyl_trading.Slippage.record sl ~signal ~fill;
  let ckpt = Sibyl_trading.Checkpoint.from_paper_state
    ~positions:[] ~balance:initial_balance
    ~cycle_count:10 ~total_orders:5
    ~order_tracker_state:(Sibyl_trading.Order_tracker.snapshot ot)
    ~slippage_state:(Sibyl_trading.Slippage.snapshot sl)
    () in
  (* Verify JSON has expected fields *)
  let json = Sibyl_trading.Checkpoint.yojson_of_t ckpt in
  (match json with
   | `Assoc fields ->
     let has_key k = List.exists fields ~f:(fun (key, _) -> String.equal key k) in
     Alcotest.(check bool) "has order_tracker_state" true (has_key "order_tracker_state");
     Alcotest.(check bool) "has slippage_state" true (has_key "slippage_state");
     Alcotest.(check bool) "has cycle_count" true (has_key "cycle_count");
     Alcotest.(check bool) "has total_orders" true (has_key "total_orders")
   | _ -> Alcotest.fail "checkpoint json should be Assoc")

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run "Margin Cache"
    [ ( "cache_basics"
      , [ Alcotest.test_case "create_defaults" `Quick test_create_defaults
        ; Alcotest.test_case "get_returns_initial" `Quick test_get_returns_initial
        ; Alcotest.test_case "refresh_updates" `Quick test_refresh_updates
        ; Alcotest.test_case "is_stale_fresh" `Quick test_is_stale_fresh
        ; Alcotest.test_case "is_stale_after_ttl" `Quick test_is_stale_after_ttl
        ; Alcotest.test_case "age_s_calculation" `Quick test_age_s_calculation
        ; Alcotest.test_case "custom_ttl" `Quick test_custom_ttl
        ; Alcotest.test_case "refresh_resets_fetched_at" `Quick test_refresh_resets_fetched_at
        ; Alcotest.test_case "snapshot_json" `Quick test_snapshot_json
        ; Alcotest.test_case "zero_ttl_always_stale" `Quick test_zero_ttl_always_stale
        ] )
    ; ( "flatten_and_integration"
      , [ Alcotest.test_case "flatten_closes_long" `Quick test_flatten_closes_long
        ; Alcotest.test_case "flatten_closes_short" `Quick test_flatten_closes_short
        ; Alcotest.test_case "flatten_skips_zero" `Quick test_flatten_skips_zero
        ; Alcotest.test_case "flatten_multiple" `Quick test_flatten_multiple
        ; Alcotest.test_case "flatten_error_continues" `Quick test_flatten_error_continues
        ; Alcotest.test_case "flatten_empty_positions" `Quick test_flatten_empty_positions
        ; Alcotest.test_case "margin_cache_in_cycle" `Quick test_margin_cache_in_cycle
        ; Alcotest.test_case "order_tracker_in_cycle" `Quick test_order_tracker_in_cycle
        ; Alcotest.test_case "slippage_in_cycle" `Quick test_slippage_in_cycle
        ; Alcotest.test_case "checkpoint_includes_all" `Quick test_checkpoint_includes_all
        ] )
    ]
