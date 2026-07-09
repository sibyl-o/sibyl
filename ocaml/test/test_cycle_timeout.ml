(** Tests for cycle timeout, signal handling, and per-cycle P&L freshness. *)

open! Core
open! Async
open Sibyl_contract.Instrument

let run_async f = Thread_safe.block_on_async_exn f

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

module PaperTrader = Sibyl_trading.Trader.Make(Sibyl_exchange.Paper)

(** Configurable async delay for get_orderbook — non-blocking so Async scheduler
    can fire timeout timers.  Set to 0.0 for instant response. *)
let slow_delay_s = ref 0.0

module SlowPaper : Sibyl_exchange.Exchange_intf.EXCHANGE
  with type connection = Sibyl_exchange.Paper.connection = struct
  include Sibyl_exchange.Paper
  let get_orderbook conn instrument =
    let delay = !slow_delay_s in
    if Float.(delay > 0.0) then
      let%bind () = after (sec delay) in
      Sibyl_exchange.Paper.get_orderbook conn instrument
    else
      Sibyl_exchange.Paper.get_orderbook conn instrument
end

module SlowPaperTrader = Sibyl_trading.Trader.Make(SlowPaper)

let make_ob () =
  { instrument = btc_perp
  ; bids = [ { price_cents = 9500_00; quantity = 100 } ]
  ; asks = [ { price_cents = 9510_00; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

let make_strategy () =
  Sibyl_trading.Strategy_intf.
    { name = "test"
    ; on_tick = (fun _obs _regime -> [])
    ; on_fill = (fun _ -> ())
    ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
    ; get_vol_arb_status = None
    }

(** A strategy that emits a signal every tick — mirrors
    [test_trader_strategy.ml]'s [test_normal_cycle] fixture (same instrument,
    price, quantity, zero greeks) which is proven to clear the full risk-gate
    ladder with default limits and no configured gates, so a cycle that
    reaches [execute_checked] with this strategy places a real order. Used by
    [test_stale_cycle_order_discarded] below, where that matters. *)
let signaling_strategy () =
  Sibyl_trading.Strategy_intf.
    { name = "test-signaling"
    ; on_tick = (fun _obs _regime ->
        [ { instrument = btc_perp; side = Buy; price_cents = 9510_00
          ; quantity = 1; reason = "test signal" } ])
    ; on_fill = (fun _ -> ())
    ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
    ; get_vol_arb_status = None
    }

(* ── Test 1: Normal cycle completes within timeout ─── *)

let test_normal_completes () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let cycle_count = ref 0 in
    let%bind () =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01)
        ~on_cycle:(fun result ->
          cycle_count := !cycle_count + 1;
          Alcotest.(check bool) "no timeout errors" true
            (not (List.exists result.errors
               ~f:(String.is_substring ~substring:"timed out")));
          state.running <- false;
          return ())
        ~cycle_timeout_s:5.0
        ()
    in
    Alcotest.(check bool) "ran at least 1 cycle" true (!cycle_count >= 1);
    return ())

(* ── Test 2: Timeout returns error ──────────────────── *)

let test_timeout_returns_error () =
  run_async (fun () ->
    slow_delay_s := 2.0;  (* 2s delay, 0.1s timeout → timeout fires *)
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = SlowPaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let got_timeout = ref false in
    let%bind () =
      SlowPaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01)
        ~on_cycle:(fun result ->
          if List.exists result.errors
               ~f:(String.is_substring ~substring:"timed out")
          then got_timeout := true;
          state.running <- false;
          return ())
        ~cycle_timeout_s:0.1
        ()
    in
    slow_delay_s := 0.0;
    Alcotest.(check bool) "got timeout error" true !got_timeout;
    return ())

(* ── Test 3: Timeout skips checkpoint ───────────────── *)

let test_timeout_skips_checkpoint () =
  run_async (fun () ->
    slow_delay_s := 2.0;  (* 2s delay, 0.1s timeout → timeout fires *)
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = SlowPaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let checkpoint_called = ref false in
    let%bind () =
      SlowPaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01)
        ~on_cycle:(fun _result ->
          state.running <- false;
          return ())
        ~on_checkpoint:(fun () ->
          checkpoint_called := true;
          return ())
        ~cycle_timeout_s:0.1
        ()
    in
    slow_delay_s := 0.0;
    Alcotest.(check bool) "checkpoint NOT called on timeout" false !checkpoint_called;
    return ())

(* ── Test 4: Loop continues after timeout ───────────── *)

let test_loop_continues_after_timeout () =
  run_async (fun () ->
    slow_delay_s := 2.0;  (* first cycle will timeout *)
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = SlowPaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let cycle_count = ref 0 in
    let%bind () =
      SlowPaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01)
        ~on_cycle:(fun _result ->
          cycle_count := !cycle_count + 1;
          (* After first cycle (timeout), make subsequent cycles fast *)
          slow_delay_s := 0.0;
          if !cycle_count >= 2 then state.running <- false;
          return ())
        ~cycle_timeout_s:0.1
        ()
    in
    slow_delay_s := 0.0;
    Alcotest.(check bool) "ran at least 2 cycles" true (!cycle_count >= 2);
    return ())

(* ── Zombie guard (T2 Task 5): self-restart after N consecutive
   cycle timeouts ─────────────────────────────────────────────────
   Reuses the SAME slow-exchange mechanism [test_timeout_returns_error] etc.
   use to force a cycle timeout ([SlowPaper]/[slow_delay_s] + [SlowPaperTrader]
   + a small [cycle_timeout_s]) rather than inventing a parallel slow-strategy
   helper — the file's existing timeout tests already force this exact
   condition, so this stays consistent with that pattern. *)

(* Test: the injected ~on_zombie hook fires once consecutive_cycle_timeouts
   reaches ~max_consecutive_cycle_timeouts. slow_delay_s is left elevated for
   the WHOLE run (unlike test_loop_continues_after_timeout, which resets it
   after cycle 1) so every cycle times out and the counter climbs
   monotonically: 1, 2, 3 -> guard trips on the 3rd. Non-vacuous: if the guard
   never fired, or fired on cycle 1 or 2, both assertions below would fail. *)
let test_zombie_guard_exits_after_consecutive_timeouts () =
  run_async (fun () ->
    slow_delay_s := 2.0;  (* every cycle will time out against the 0.1s bound *)
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = SlowPaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let zombie_fired = ref false in
    let cycle_count = ref 0 in
    let%bind () =
      SlowPaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01) ~cycle_timeout_s:0.1
        ~max_consecutive_cycle_timeouts:3
        ~on_zombie:(fun () -> zombie_fired := true; state.running <- false)
        ~on_cycle:(fun _result ->
          cycle_count := !cycle_count + 1;
          (* Safety valve: stop after 10 cycles even if the guard never fires,
             so a broken implementation fails the test instead of hanging it. *)
          if !cycle_count >= 10 then state.running <- false;
          return ())
        ()
    in
    slow_delay_s := 0.0;
    Alcotest.(check bool) "zombie guard fired after 3 consecutive timeouts" true !zombie_fired;
    Alcotest.(check bool) "counter reached threshold" true
      (state.consecutive_cycle_timeouts >= 3);
    return ())

(* Companion test: a SINGLE timeout followed by healthy cycles must NOT trip
   the guard — the counter resets on the first non-timeout cycle. Mirrors
   [test_loop_continues_after_timeout]'s reset-after-first-cycle pattern.
   Non-vacuous: without the reset (`else state.consecutive_cycle_timeouts <-
   0`), the counter would stay pinned at 1 from cycle 1 forever (never
   incremented past 1 either, since only cycle 1 times out) instead of
   returning to 0 — so the final-value assertion below distinguishes
   "reset happened" from "reset is missing". *)
let test_zombie_guard_resets_after_healthy_cycle () =
  run_async (fun () ->
    slow_delay_s := 2.0;  (* only the first cycle will time out *)
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = SlowPaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let zombie_fired = ref false in
    let cycle_count = ref 0 in
    let%bind () =
      SlowPaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01) ~cycle_timeout_s:0.1
        ~max_consecutive_cycle_timeouts:2
        ~on_zombie:(fun () -> zombie_fired := true; state.running <- false)
        ~on_cycle:(fun _result ->
          cycle_count := !cycle_count + 1;
          (* After the first (timed-out) cycle, make every subsequent cycle
             healthy -- exactly the toggle test_loop_continues_after_timeout
             uses. *)
          slow_delay_s := 0.0;
          if !cycle_count >= 4 then state.running <- false;
          return ())
        ()
    in
    slow_delay_s := 0.0;
    Alcotest.(check bool) "zombie guard never fired (only 1 consecutive timeout)"
      false !zombie_fired;
    Alcotest.(check int) "counter reset to 0 after the first healthy cycle"
      0 state.consecutive_cycle_timeouts;
    return ())

(* ── Test 5: No timeout when None ──────────────────── *)

let test_no_timeout_when_none () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let checkpoint_called = ref false in
    let%bind () =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01)
        ~on_cycle:(fun _result ->
          state.running <- false;
          return ())
        ~on_checkpoint:(fun () ->
          checkpoint_called := true;
          return ())
        (* No cycle_timeout_s — should work fine *)
        ()
    in
    Alcotest.(check bool) "checkpoint called (no timeout)" true !checkpoint_called;
    return ())

(* ── Test 6: P&L updated each cycle ────────────────── *)

let test_pnl_updated_each_cycle () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    conn.balance <-
      { conn.balance with total_equity_cents = 50_000_00 };
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let pnl_tracker =
      Sibyl_trading.Pnl_tracker.create ~initial_equity_cents:0 ()
    in
    let cycle_count = ref 0 in
    (* on_cycle mirrors what main.ml does: fetch positions + balance, update P&L *)
    let on_cycle (_result : Sibyl_trading.Trader.cycle_result) =
      cycle_count := !cycle_count + 1;
      let%bind pos_result = Sibyl_exchange.Paper.get_positions conn in
      let unrealized = match pos_result with
        | Ok positions ->
          List.fold positions ~init:0 ~f:(fun acc p -> acc + p.unrealized_pnl_cents)
        | Error _ -> pnl_tracker.session_unrealized_cents
      in
      let%bind bal_result = Sibyl_exchange.Paper.get_balance conn in
      let equity = match bal_result with
        | Ok b -> b.total_equity_cents
        | Error _ -> pnl_tracker.last_equity_cents
      in
      Sibyl_trading.Pnl_tracker.update_mark pnl_tracker
        ~unrealized_cents:unrealized ~equity_cents:equity;
      if !cycle_count >= 3 then state.running <- false;
      return ()
    in
    let%bind () =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01)
        ~on_cycle ~pnl_tracker ()
    in
    Alcotest.(check bool) "equity updated from balance" true
      (pnl_tracker.last_equity_cents = 50_000_00);
    return ())

(* ── Test 7: Config defaults ───────────────────────── *)

let test_config_timeout_default () =
  let config = Sibyl_config.Schema.default in
  Alcotest.(check (float 0.01)) "cycle_timeout_s" 30.0 config.cycle_timeout_s

(* ── Test 8: Signal sets running false ─────────────── *)

let test_signal_sets_running_false () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    (* Simulate what signal handler does *)
    state.running <- false;
    let%bind () =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01) ()
    in
    (* Loop should exit immediately without running any cycles *)
    Alcotest.(check int) "no cycles run" 0 state.cycle_count;
    return ())

(* ── Test: request_shutdown interrupts the inter-cycle sleep ────────
   (T2 Task 4: SIGTERM must not wait out the full `interval` sleep before
   the loop notices `running = false`.) *)

let test_request_shutdown_interrupts_sleep () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    (* long interval; request shutdown right after cycle 1 so the sleep is cut short *)
    let loop =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 30.0)
        ~on_cycle:(fun _ -> PaperTrader.request_shutdown state; return ())
        ()
    in
    (* if the sleep were NOT interruptible this would take ~30s; bound it well under *)
    match%bind Clock.with_timeout (sec 5.0) loop with
    | `Result () ->
      Alcotest.(check bool) "loop exited promptly on request_shutdown" true (not state.running);
      return ()
    | `Timeout -> Alcotest.fail "run_with_strategy did not honor request_shutdown within 5s")

(* ── Test 9: Monitor.try_with logs an on_cycle exception and continues ──
   (T2 stabilization: an uncaught exception anywhere in the wrapped cycle
   body must not kill the Async scheduler.) [on_cycle] runs inside the new
   Monitor.try_with, so raising there exercises the safety net directly
   without depending on where inside run_strategy_cycle a real fault would
   occur. If the exception were NOT caught, [run_with_strategy]'s enclosing
   [Thread_safe.block_on_async_exn] would re-raise it and this test would
   fail/error instead of observing cycle 4. *)

let test_cycle_exception_continues () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let cycle_count = ref 0 in
    let%bind () =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01)
        ~on_cycle:(fun _result ->
          cycle_count := !cycle_count + 1;
          if !cycle_count = 2 then failwith "boom: simulated on_cycle fault";
          if !cycle_count >= 4 then state.running <- false;
          return ())
        ()
    in
    Alcotest.(check bool) "loop survived the raise and kept going" true
      (!cycle_count >= 4);
    Alcotest.(check bool) "cycle_count (state) also advanced past the raise" true
      (state.cycle_count >= 4);
    return ())

(* ── Test 10: cycle_count advances even on a killed cycle ──
   (T2 stabilization: the counter is now incremented at the TOP of the loop's
   else-branch, before run_strategy_cycle's kill-switch check can short-circuit
   the cycle body — so "every iteration" really means every iteration.) *)

let test_cycle_count_advances_on_kill () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    Sibyl_risk.Kill_switch.trip kill_switch ~reason:"test: pre-tripped";
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let cycle_count = ref 0 in
    let%bind () =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01)
        ~on_cycle:(fun result ->
          cycle_count := !cycle_count + 1;
          Alcotest.(check bool) "cycle result reports KILLED" true
            (List.exists result.errors ~f:(String.is_substring ~substring:"KILLED"));
          if !cycle_count >= 3 then state.running <- false;
          return ())
        ()
    in
    Alcotest.(check bool) "state.cycle_count advanced despite every cycle being killed" true
      (state.cycle_count >= 3);
    return ())

(* ── IPC staleness circuit-breaker (roadmap D2) ────── *)

(* A bridge pointing at an empty dir: the heartbeat file never exists, so
   [check_sibyl_alive] returns false every cycle (deterministically stale).
   We call run_strategy_cycle directly — the run_with_strategy loop writes a
   heartbeat after each cycle, which would mask the staleness. *)
let stale_bridge () =
  let dir = Core_unix.mkdtemp "/tmp/d2_breaker_test_" in
  Sibyl_ipc.Bridge.create ~base_dir:dir ()

let d2_setup () =
  let%bind result = Sibyl_exchange.Paper.connect () in
  let conn = Result.ok_exn result in
  Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
  let state = PaperTrader.create_state conn in
  let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
  let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
  let strategy = make_strategy () in
  return (state, kill_switch, risk_limits, strategy)

let test_ipc_staleness_breaker_trips () =
  run_async (fun () ->
    let bridge = stale_bridge () in
    let%bind (state, kill_switch, risk_limits, strategy) = d2_setup () in
    let cycle () =
      PaperTrader.run_strategy_cycle state ~instruments:[ btc_perp ]
        ~strategy ~kill_switch ~risk_limits ~bridge
        ~ipc_staleness_max_consecutive:2 ()
    in
    let%bind _ = cycle () in
    Alcotest.(check int) "1 consecutive stale" 1 state.consecutive_ipc_stale;
    Alcotest.(check bool) "not tripped at 1" true
      (Result.is_ok (Sibyl_risk.Kill_switch.check kill_switch));
    let%bind _ = cycle () in
    Alcotest.(check int) "2 consecutive stale" 2 state.consecutive_ipc_stale;
    Alcotest.(check bool) "tripped at threshold 2" true
      (Result.is_error (Sibyl_risk.Kill_switch.check kill_switch));
    return ())

let test_ipc_staleness_no_param_never_trips () =
  run_async (fun () ->
    let bridge = stale_bridge () in
    let%bind (state, kill_switch, risk_limits, strategy) = d2_setup () in
    let cycle () =
      (* No ~ipc_staleness_max_consecutive → default behavior: warn-only. *)
      PaperTrader.run_strategy_cycle state ~instruments:[ btc_perp ]
        ~strategy ~kill_switch ~risk_limits ~bridge ()
    in
    let%bind _ = cycle () in
    let%bind _ = cycle () in
    let%bind _ = cycle () in
    Alcotest.(check bool) "counter still advances" true (state.consecutive_ipc_stale >= 1);
    Alcotest.(check bool) "never tripped without the gate" true
      (Result.is_ok (Sibyl_risk.Kill_switch.check kill_switch));
    return ())

(* ── Daily P&L-attribution publish (roadmap D4) ────── *)

let make_strategy_with_greeks (g : Sibyl_contract.Greeks.t) =
  Sibyl_trading.Strategy_intf.
    { name = "test"
    ; on_tick = (fun _obs _regime -> [])
    ; on_fill = (fun _ -> ())
    ; portfolio_greeks = (fun () -> g)
    ; get_vol_arb_status = None
    }

let write_spot_fixture dir ~ticker ~price =
  let json =
    sprintf {|{"as_of":"t","source":"test","prices":{"%s":%f}}|} ticker price
  in
  Out_channel.write_all (dir ^/ "spot_prices.json") ~data:json

let utc_today () = Date.today ~zone:Time_float.Zone.utc |> Date.to_string
let utc_yesterday () =
  Date.add_days (Date.today ~zone:Time_float.Zone.utc) (-1) |> Date.to_string

(* Run one strategy cycle directly (the publish fires in its tail), with the
   day-open snapshot pre-seeded so a fresh UTC day crosses the boundary. *)
let test_daily_pnl_attribution_publish () =
  run_async (fun () ->
    let dir = Core_unix.mkdtemp "/tmp/d4_pnl_test_" in
    let bridge = Sibyl_ipc.Bridge.create ~base_dir:dir () in
    write_spot_fixture dir ~ticker:"BTC" ~price:95000.0;
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    (* prior daily boundary: spot $94000, equity 900000c, yesterday *)
    state.prev_attr_spot <- Some 94000.0;
    state.day_open_equity_cents <- 900_000;
    state.last_attr_date <- utc_yesterday ();
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let greeks : Sibyl_contract.Greeks.t =
      { delta = 0.5; gamma = 0.0; theta = 0.0; vega = 0.0; rho = 0.0 }
    in
    let strategy = make_strategy_with_greeks greeks in
    let pnl_tracker = Sibyl_trading.Pnl_tracker.create ~initial_equity_cents:0 () in
    Sibyl_trading.Pnl_tracker.update_mark pnl_tracker
      ~unrealized_cents:0 ~equity_cents:1_000_000;
    let%bind _ =
      PaperTrader.run_strategy_cycle state ~instruments:[ btc_perp ]
        ~strategy ~kill_switch ~risk_limits ~bridge ~pnl_tracker
        ~primary_underlying:"BTC" ()
    in
    let path = dir ^/ "pnl_attribution.json" in
    Alcotest.(check bool) "attribution file written" true (Sys_unix.file_exists_exn path);
    let parsed =
      Sibyl_ipc.Message.pnl_attribution_ipc_of_yojson
        (Yojson.Safe.from_string (In_channel.read_all path))
    in
    Alcotest.(check string) "date is today (UTC)" (utc_today ()) parsed.date;
    Alcotest.(check int) "n_days" 1 parsed.n_days;
    (* total = equity delta = 1_000_000 - 900_000 = 100_000 *)
    Alcotest.(check int) "total" 100_000 parsed.total_pnl_cents;
    (* delta P&L = 0.5 * dS(1000) * qty(1) * multiplier(100) = 50_000 *)
    Alcotest.(check int) "delta_pnl" 50_000 parsed.delta_pnl_cents;
    Alcotest.(check int) "vega in residual (dVol=0)" 0 parsed.vega_pnl_cents;
    (* residual = total - delta - gamma - theta - vega = 100_000 - 50_000 = 50_000 *)
    Alcotest.(check int) "residual" 50_000 parsed.residual_cents;
    (* day-open snapshot rolled forward *)
    Alcotest.(check (option (float 0.001))) "prev_spot rolled" (Some 95000.0)
      state.prev_attr_spot;
    Alcotest.(check string) "last_attr_date rolled" (utc_today ()) state.last_attr_date;
    return ())

let test_no_republish_same_day () =
  run_async (fun () ->
    let dir = Core_unix.mkdtemp "/tmp/d4_pnl_test_" in
    let bridge = Sibyl_ipc.Bridge.create ~base_dir:dir () in
    write_spot_fixture dir ~ticker:"BTC" ~price:95000.0;
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    state.prev_attr_spot <- Some 94000.0;
    state.day_open_equity_cents <- 900_000;
    state.last_attr_date <- utc_today ();  (* already published today *)
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let pnl_tracker = Sibyl_trading.Pnl_tracker.create ~initial_equity_cents:0 () in
    let%bind _ =
      PaperTrader.run_strategy_cycle state ~instruments:[ btc_perp ]
        ~strategy ~kill_switch ~risk_limits ~bridge ~pnl_tracker
        ~primary_underlying:"BTC" ()
    in
    Alcotest.(check bool) "no republish on the same UTC day" false
      (Sys_unix.file_exists_exn (dir ^/ "pnl_attribution.json"));
    return ())

(* A 9-strike BS-priced call chain (IV=0.25, 30d) the SVI calibrator recovers —
   mirrors test_live_surface's proven fixture. Published iv=0 so effective_iv
   inverts from mid (free-Alpaca shape). Writes options_chain.json so the D4
   publish can source today's ATM IV and attribute vega (dVol). *)
let write_chain_fixture dir ~underlying ~spot =
  (* Build the chain JSON directly (the Message `to_yojson` is not exposed in
     the .mli — IPC only reads chains). Keys match options_chain_queue_of_yojson,
     incl. the [@key "type"] on contract_type. *)
  let tte_days = 30.0 in
  let tte = tte_days /. 365.0 in
  let rate = 0.05 in
  let target_iv = 0.25 in
  let expiry =
    Date.to_string
      (Date.add_days (Date.today ~zone:Time_float.Zone.utc) (Int.of_float tte_days))
  in
  let strikes = [ 220.0; 230.0; 240.0; 245.0; 250.0; 255.0; 260.0; 270.0; 280.0 ] in
  let contract_json k : Yojson.Safe.t =
    let bs_price =
      match
        Sibyl_pricing.Black_scholes.price
          { spot; strike = k; tte; vol = target_iv; rate
          ; option_type = Sibyl_contract.Instrument.Call }
      with
      | Ok p -> p
      | Error _ -> Alcotest.fail "BS pricing setup failed"
    in
    `Assoc
      [ "occ_symbol", `String (sprintf "%s%dC" underlying (Int.of_float k))
      ; "underlying", `String underlying
      ; "strike", `Float k
      ; "expiry", `String expiry
      ; "type", `String "call"
      ; "bid", `Float (bs_price -. 0.05)
      ; "ask", `Float (bs_price +. 0.05)
      ; "last", `Float bs_price
      ; "volume", `Int 100
      ; "oi", `Int 50
      ; "iv", `Float 0.0
      ; "delta", `Float 0.0
      ; "gamma", `Float 0.0
      ; "theta", `Float 0.0
      ; "vega", `Float 0.0
      ]
  in
  let json : Yojson.Safe.t =
    `Assoc
      [ ( "tickers"
        , `List
            [ `Assoc
                [ "underlying", `String underlying
                ; "contracts", `List (List.map strikes ~f:contract_json)
                ]
            ] )
      ; "total_contracts", `Int (List.length strikes)
      ; "updated_at", `String "t"
      ]
  in
  Out_channel.write_all (dir ^/ "options_chain.json") ~data:(Yojson.Safe.to_string json)

(* With an options chain present, the publish calibrates an SVI surface, samples
   today's 30d ATM IV (~0.25), diffs against the seeded prior (0.20), and
   attributes vega — instead of dumping it in the residual (the dVol=0 case
   covered by [test_daily_pnl_attribution_publish]). *)
let test_daily_pnl_attribution_vega () =
  run_async (fun () ->
    let dir = Core_unix.mkdtemp "/tmp/d4_vega_test_" in
    let bridge = Sibyl_ipc.Bridge.create ~base_dir:dir () in
    write_spot_fixture dir ~ticker:"AAPL" ~price:250.0;
    write_chain_fixture dir ~underlying:"AAPL" ~spot:250.0;
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    (* prior boundary: spot $248, ATM vol 0.20, equity 900000c, yesterday *)
    state.prev_attr_spot <- Some 248.0;
    state.prev_attr_vol <- Some 0.20;
    state.day_open_equity_cents <- 900_000;
    state.last_attr_date <- utc_yesterday ();
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let greeks : Sibyl_contract.Greeks.t =
      { delta = 0.0; gamma = 0.0; theta = 0.0; vega = 10.0; rho = 0.0 }
    in
    let strategy = make_strategy_with_greeks greeks in
    let pnl_tracker = Sibyl_trading.Pnl_tracker.create ~initial_equity_cents:0 () in
    Sibyl_trading.Pnl_tracker.update_mark pnl_tracker
      ~unrealized_cents:0 ~equity_cents:1_000_000;
    let%bind _ =
      PaperTrader.run_strategy_cycle state ~instruments:[ btc_perp ]
        ~strategy ~kill_switch ~risk_limits ~bridge ~pnl_tracker
        ~primary_underlying:"AAPL" ()
    in
    let path = dir ^/ "pnl_attribution.json" in
    Alcotest.(check bool) "attribution written" true (Sys_unix.file_exists_exn path);
    let parsed =
      Sibyl_ipc.Message.pnl_attribution_ipc_of_yojson
        (Yojson.Safe.from_string (In_channel.read_all path))
    in
    (* vega>0 and dVol = today_atm(~0.25) - prior(0.20) > 0 → vega is ATTRIBUTED
       (positive), no longer dumped in the residual. *)
    Alcotest.(check bool) "vega attributed (dVol sourced from SVI ATM IV)" true
      (parsed.vega_pnl_cents > 0);
    Alcotest.(check bool) "prev_attr_vol rolled to today's ATM IV" true
      (Option.is_some state.prev_attr_vol);
    return ())

(* ── Generation guard (T3 Task 2) ──────────────────────────────────
   T2's per-cycle Clock.with_timeout abandons run_strategy_cycle on timeout,
   but Async never cancels it — so a slow-but-succeeding venue can leave an
   abandoned cycle that resolves LATE and places orders concurrently with the
   next (already-running) cycle: a double-trade. state.generation is bumped
   on every `Timeout outcome; run_strategy_cycle's order-placement sites
   compare their captured cycle_generation against the (possibly-since-bumped)
   state.generation and discard a stale attempt instead of executing it. *)

(* Non-vacuous minimum, pair 1: a timed-out cycle bumps state.generation.
   NOTE: this forces 3 consecutive timeouts, which collides with T2's zombie
   guard (default max_consecutive_cycle_timeouts = 3, default on_zombie =
   Core.exit 1) — without ~on_zombie overridden to a no-op, the guard fires
   on the 3rd timeout and exits the WHOLE test process before the assertion
   below ever runs (confirmed experimentally: the bare brief snippet silently
   killed the test binary mid-suite). Overriding ~on_zombie here isolates
   this test to the generation guard, matching how the existing
   test_zombie_guard_* tests override it to assert on the guard itself
   instead. *)
let test_generation_advances_on_timeout () =
  run_async (fun () ->
    slow_delay_s := 2.0;  (* force timeout vs the 0.1s bound *)
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = SlowPaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let gen0 = state.generation in
    let n = ref 0 in
    let%bind () =
      SlowPaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01) ~cycle_timeout_s:0.1
        ~on_zombie:(fun () -> ())
        ~on_cycle:(fun _ -> incr n; if !n >= 3 then state.running <- false; return ())
        ()
    in
    slow_delay_s := 0.0;
    Alcotest.(check bool) "generation advanced on timed-out cycles" true
      (state.generation > gen0);
    return ())

(* Non-vacuous minimum, pair 2 (companion): a run that never times out must
   leave state.generation unchanged — without this, pair 1 alone can't
   distinguish "bumped only on timeout" from "bumped every cycle" (which
   would defeat the guard: cycle N+1 would never match ANY cycle_generation,
   including its own). *)
let test_generation_unchanged_without_timeout () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = PaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = make_strategy () in
    let gen0 = state.generation in
    let n = ref 0 in
    let%bind () =
      PaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01) ~cycle_timeout_s:5.0
        ~on_cycle:(fun _ -> incr n; if !n >= 3 then state.running <- false; return ())
        ()
    in
    Alcotest.(check int) "ran 3 healthy cycles" 3 !n;
    Alcotest.(check int) "generation unchanged (no timeout)" gen0 state.generation;
    return ())

(* Stronger end-to-end assertion: the abandoned cycle's order is actually
   DISCARDED at the execute_checked call site, not merely "the counter moved".
   Sequence: cycle 1's get_orderbook call is in flight (2s delay) when the
   0.1s cycle_timeout fires; run_with_strategy abandons it (generation 0->1)
   and moves on. on_cycle resets slow_delay_s to 0 as soon as the timeout is
   observed — SlowPaper reads slow_delay_s at CALL time, before `after`, so
   this has no effect on cycle 1's already-in-flight wait, only on later
   calls — so cycle 2 runs fast, captures cycle_generation=1 (matches
   state.generation=1), and its signal clears the guard and places a real
   order. Cycle 1's abandoned Deferred wakes on its OWN captured 2s delay
   (independent of run_with_strategy having already returned — Async does
   not cancel it) and reaches the SAME execute_checked call site with its
   captured cycle_generation=0, now stale against state.generation=1: the
   guard must discard it. The extra `after (sec 2.2)` below keeps this test's
   own Deferred (and hence the shared Async scheduler, via
   Thread_safe.block_on_async_exn) alive long enough for that wakeup to
   actually happen before we assert. *)
let test_stale_cycle_order_discarded () =
  run_async (fun () ->
    slow_delay_s := 2.0;
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    Sibyl_exchange.Paper.inject_orderbook conn (make_ob ());
    let state = SlowPaperTrader.create_state conn in
    let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
    let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
    let strategy = signaling_strategy () in
    let log_dir = Core_unix.mkdtemp "/tmp/t3_stale_order_test_" in
    let log_path = log_dir ^/ "trader.jsonl" in
    let logger = Sibyl_trading.Log.create ~min_level:Warn ~path:log_path () in
    let cycle_count = ref 0 in
    let%bind () =
      SlowPaperTrader.run_with_strategy state
        ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
        ~interval:(sec 0.01) ~cycle_timeout_s:0.1 ~logger
        ~on_cycle:(fun _ ->
          incr cycle_count;
          slow_delay_s := 0.0;
          if !cycle_count >= 2 then state.running <- false;
          return ())
        ()
    in
    (* Cycle 1's abandoned Deferred is still asleep on its own 2s delay
       (started ~t=0); give it time to wake, resume, and reach (and be
       discarded by) the guarded execute_checked site before asserting. *)
    let%bind () = after (sec 2.2) in
    Sibyl_trading.Log.close logger;
    slow_delay_s := 0.0;
    Alcotest.(check int) "only cycle 2's order counted, cycle 1's stale order discarded"
      1 state.total_orders;
    let log_contents = In_channel.read_all log_path in
    Alcotest.(check bool) "stale order discard was logged" true
      (String.is_substring log_contents ~substring:"stale_cycle_order_discarded");
    return ())

(* ── inter_cycle_wait: watchdog-aware sliced sleep ──────────────────────
   An interval >= WatchdogSec (earnings_straddle/dispersion: 300s vs the
   sibyl-strat@ unit's WatchdogSec=300) starved WATCHDOG=1 mid-sleep and got
   the arm SIGABRT'd every cycle. The wait must pet BETWEEN slices and stay
   shutdown-responsive at slice granularity. *)

let test_inter_cycle_wait_pets_between_slices () =
  run_async (fun () ->
    let pets = ref 0 in
    let shutdown = Ivar.create () in
    let%bind () =
      PaperTrader.inter_cycle_wait
        ~slice_s:0.02
        ~notify:(fun () -> incr pets)
        ~shutdown
        (Time_float.Span.of_sec 0.1)
    in
    (* 0.1s interval / 0.02s slices = 5 completed slices = 5 pets. With the
       pre-fix single [after interval] there would be ZERO pets in here. *)
    Alcotest.(check int) "one pet per completed slice" 5 !pets;
    return ())

let test_inter_cycle_wait_shutdown_interrupts_slice () =
  run_async (fun () ->
    let pets = ref 0 in
    let shutdown = Ivar.create () in
    let start = Time_float.now () in
    upon (after (sec 0.03)) (fun () -> Ivar.fill_if_empty shutdown ());
    let%bind () =
      PaperTrader.inter_cycle_wait
        ~slice_s:0.5
        ~notify:(fun () -> incr pets)
        ~shutdown
        (Time_float.Span.of_sec 30.0)
    in
    let elapsed_s = Time_float.Span.to_sec (Time_float.diff (Time_float.now ()) start) in
    (* < 0.4s distinguishes PROMPT return (~0.03s) from a regression that only
       notices shutdown at the slice boundary (0.5s), with CI-load margin. *)
    Alcotest.(check bool)
      (sprintf "returned promptly on shutdown (%.3fs)" elapsed_s)
      true
      Float.(elapsed_s < 0.4);
    Alcotest.(check int) "no completed slice, no pets" 0 !pets;
    return ())

let test_inter_cycle_wait_slice_longer_than_interval () =
  run_async (fun () ->
    let pets = ref 0 in
    let shutdown = Ivar.create () in
    let%bind () =
      PaperTrader.inter_cycle_wait
        ~slice_s:0.5
        ~notify:(fun () -> incr pets)
        ~shutdown
        (Time_float.Span.of_sec 0.03)
    in
    (* Float.min clamps the only slice to the interval — exactly one pet. *)
    Alcotest.(check int) "single clamped slice, single pet" 1 !pets;
    return ())

let test_inter_cycle_wait_rejects_nonpositive_slice () =
  run_async (fun () ->
    let shutdown = Ivar.create () in
    match
      Or_error.try_with (fun () ->
        don't_wait_for
          (PaperTrader.inter_cycle_wait
             ~slice_s:0.0
             ~notify:(fun () -> ())
             ~shutdown
             (Time_float.Span.of_sec 1.0)))
    with
    | Ok () -> Alcotest.fail "slice_s = 0 must be rejected (would spin forever)"
    | Error _ -> return ())

let test_effective_slice_clamps_to_half_watchdog () =
  (* systemd's $WATCHDOG_USEC couples the slice to the REAL watchdog window:
     an operator lowering WatchdogSec below 2x the default slice must not
     silently re-introduce the flap this fix removes. *)
  Alcotest.(check (float 1e-9)) "clamped to half the window"
    5.0
    (PaperTrader.effective_slice_s ~slice_s:60.0 ~watchdog_usec_env:(Some "10000000"));
  Alcotest.(check (float 1e-9)) "large window keeps the default"
    60.0
    (PaperTrader.effective_slice_s ~slice_s:60.0 ~watchdog_usec_env:(Some "600000000"));
  Alcotest.(check (float 1e-9)) "absent env keeps the default"
    60.0
    (PaperTrader.effective_slice_s ~slice_s:60.0 ~watchdog_usec_env:None);
  Alcotest.(check (float 1e-9)) "garbage env keeps the default"
    60.0
    (PaperTrader.effective_slice_s ~slice_s:60.0 ~watchdog_usec_env:(Some "banana"))

let test_inter_cycle_wait_zero_interval_returns () =
  run_async (fun () ->
    let pets = ref 0 in
    let shutdown = Ivar.create () in
    let%bind () =
      PaperTrader.inter_cycle_wait
        ~slice_s:0.02
        ~notify:(fun () -> incr pets)
        ~shutdown
        (Time_float.Span.of_sec 0.0)
    in
    Alcotest.(check int) "no slices, no pets" 0 !pets;
    return ())

(* ── Runner ─────────────────────────────────────────── *)

let () =
  Alcotest.run
    "cycle_timeout"
    [ ( "timeout"
      , [ Alcotest.test_case "normal_completes" `Quick test_normal_completes
        ; Alcotest.test_case "timeout_returns_error" `Slow test_timeout_returns_error
        ; Alcotest.test_case "timeout_skips_checkpoint" `Slow test_timeout_skips_checkpoint
        ; Alcotest.test_case "loop_continues" `Slow test_loop_continues_after_timeout
        ; Alcotest.test_case "no_timeout_when_none" `Quick test_no_timeout_when_none
        ] )
    ; ( "zombie_guard"
      , [ Alcotest.test_case "exits_after_consecutive_timeouts" `Slow
            test_zombie_guard_exits_after_consecutive_timeouts
        ; Alcotest.test_case "resets_after_healthy_cycle" `Slow
            test_zombie_guard_resets_after_healthy_cycle
        ] )
    ; ( "pnl"
      , [ Alcotest.test_case "updated_each_cycle" `Quick test_pnl_updated_each_cycle ] )
    ; ( "config"
      , [ Alcotest.test_case "default" `Quick test_config_timeout_default ] )
    ; ( "signal"
      , [ Alcotest.test_case "sets_running_false" `Quick test_signal_sets_running_false
        ; Alcotest.test_case "request_shutdown_interrupts_sleep" `Quick
            test_request_shutdown_interrupts_sleep
        ] )
    ; ( "resilience"
      , [ Alcotest.test_case "cycle_exception_continues" `Quick test_cycle_exception_continues
        ; Alcotest.test_case "cycle_count_advances_on_kill" `Quick test_cycle_count_advances_on_kill
        ] )
    ; ( "ipc_staleness_breaker"
      , [ Alcotest.test_case "trips_after_threshold" `Quick test_ipc_staleness_breaker_trips
        ; Alcotest.test_case "no_param_never_trips" `Quick test_ipc_staleness_no_param_never_trips
        ] )
    ; ( "pnl_attribution"
      , [ Alcotest.test_case "daily_publish" `Quick test_daily_pnl_attribution_publish
        ; Alcotest.test_case "no_republish_same_day" `Quick test_no_republish_same_day
        ; Alcotest.test_case "vega_attributed" `Quick test_daily_pnl_attribution_vega
        ] )
    ; ( "generation_guard"
      , [ Alcotest.test_case "advances_on_timeout" `Slow test_generation_advances_on_timeout
        ; Alcotest.test_case "unchanged_without_timeout" `Quick
            test_generation_unchanged_without_timeout
        ; Alcotest.test_case "stale_order_discarded" `Slow test_stale_cycle_order_discarded
        ] )
    ; ( "inter_cycle_wait"
      , [ Alcotest.test_case "pets_between_slices" `Quick
            test_inter_cycle_wait_pets_between_slices
        ; Alcotest.test_case "shutdown_interrupts_slice" `Quick
            test_inter_cycle_wait_shutdown_interrupts_slice
        ; Alcotest.test_case "zero_interval_returns" `Quick
            test_inter_cycle_wait_zero_interval_returns
        ; Alcotest.test_case "slice_longer_than_interval" `Quick
            test_inter_cycle_wait_slice_longer_than_interval
        ; Alcotest.test_case "rejects_nonpositive_slice" `Quick
            test_inter_cycle_wait_rejects_nonpositive_slice
        ; Alcotest.test_case "effective_slice_clamps" `Quick
            test_effective_slice_clamps_to_half_watchdog
        ] )
    ]
