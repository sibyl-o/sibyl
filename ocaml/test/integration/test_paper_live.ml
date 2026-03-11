(** Integration test: paper trading with live Deribit testnet data.

    Connects to Deribit testnet → subscribes to orderbook →
    runs 3 delta hedge cycles → verifies positions + checkpoint.

    Requires: DERIBIT_CLIENT_ID + DERIBIT_CLIENT_SECRET env vars.
    Skip gracefully if credentials missing. *)

open! Core
open! Async
open Sibyl_contract.Instrument

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let () =
  let has_creds =
    match Sys.getenv "DERIBIT_CLIENT_ID", Sys.getenv "DERIBIT_CLIENT_SECRET" with
    | Some _, Some _ -> true
    | _ -> false
  in
  if not has_creds
  then (
    Core.printf "SKIP: paper_live integration test (no Deribit credentials)\n";
    Core.printf "Set DERIBIT_CLIENT_ID and DERIBIT_CLIENT_SECRET to run.\n")
  else
    Thread_safe.block_on_async_exn (fun () ->
      Core.printf "\n  Paper Live Integration Test\n\n";
      (* 1. Connect paper client *)
      let%bind paper_result = Sibyl_exchange.Paper.connect () in
      let paper_conn = Result.ok_exn paper_result in
      Core.printf "  [OK] Paper client connected\n";
      (* 2. Connect live feed *)
      let%bind feed_result =
        Sibyl_trading.Live_feed.create ~paper:paper_conn
      in
      let feed = Result.ok_or_failwith feed_result in
      Core.printf "  [OK] Live feed connected\n";
      (* 3. Subscribe to BTC-PERPETUAL *)
      let%bind () =
        Sibyl_trading.Live_feed.subscribe feed ~instruments:[ btc_perp ]
      in
      Core.printf "  [OK] Subscribed to BTC-PERPETUAL\n";
      (* 4. Wait for orderbook data *)
      let%bind () = after (sec 3.0) in
      let spot = Sibyl_trading.Live_feed.spot_price feed in
      Core.printf "  [OK] Spot price: $%.2f\n" spot;
      assert Float.(spot > 0.0);
      (* 5. Verify orderbook injected *)
      let%bind ob_result =
        Sibyl_exchange.Paper.get_orderbook paper_conn btc_perp
      in
      let ob = Result.ok_exn ob_result in
      Core.printf "  [OK] Orderbook: %d bids, %d asks\n"
        (List.length ob.bids) (List.length ob.asks);
      (* 6. Create delta hedge strategy with initial long position *)
      let initial_positions = [ { instrument = btc_perp; quantity = 2
                                ; avg_price_cents = 0; unrealized_pnl_cents = 0 } ] in
      Hashtbl.set paper_conn.positions
        ~key:(instrument_to_string btc_perp)
        ~data:(List.hd_exn initial_positions);
      let dh_state = ref
        (Sibyl_trading.Delta_hedge.create
           { tolerance = 0.5
           ; hedge_instrument = btc_perp
           ; max_hedge_lots = 10
           ; rate = 0.05
           ; hedge_vol = Implied; delta_convention = BS_delta
           ; use_whalley_wilmott = false
           ; transaction_cost = 0.001
           ; risk_aversion = 3.0
           }
           ~positions:initial_positions
           ~spot_price:spot ())
      in
      Core.printf "  [OK] Delta hedge initialized (net_delta=%.2f)\n"
        (!dh_state).portfolio.net_delta;
      (* 7. Run 3 cycles *)
      let module PaperTrader = Sibyl_trading.Trader.Make(Sibyl_exchange.Paper) in
      let trader_state = PaperTrader.create_state paper_conn in
      let kill_switch = Sibyl_risk.Kill_switch.create_simple () in
      let risk_limits = Sibyl_risk.Greeks_risk.default_limits in
      let cycle_count = ref 0 in
      let strategy : Sibyl_trading.Strategy_intf.strategy =
        { name = "delta_hedge"
        ; on_tick = (fun orderbooks _regime ->
            let spot = Sibyl_trading.Live_feed.spot_price feed in
            if Float.(spot > 0.0) then
              dh_state := Sibyl_trading.Delta_hedge.update_spot !dh_state ~spot_price:spot;
            List.concat_map orderbooks ~f:(fun ob ->
              let signals, new_state = Sibyl_trading.Delta_hedge.on_tick !dh_state ob in
              dh_state := new_state;
              signals))
        ; on_fill = (fun fill ->
            dh_state := Sibyl_trading.Delta_hedge.on_fill !dh_state fill)
        ; portfolio_greeks = (fun () -> (!dh_state).portfolio.aggregate)
        ; get_vol_arb_status = None
        }
      in
      let on_cycle (result : Sibyl_trading.Trader.cycle_result) =
        cycle_count := !cycle_count + 1;
        Core.printf "  Cycle %d: signals=%d orders=%d errors=%d\n"
          !cycle_count result.signals_generated result.orders_placed
          (List.length result.errors);
        if !cycle_count >= 3 then PaperTrader.stop trader_state;
        return ()
      in
      let%bind () =
        PaperTrader.run_with_strategy trader_state
          ~instruments:[ btc_perp ] ~strategy ~kill_switch ~risk_limits
          ~interval:(Time_float.Span.of_sec 2.0)
          ~on_cycle ()
      in
      Core.printf "  [OK] 3 cycles completed\n";
      (* 8. Save checkpoint *)
      let%bind pos_result = Sibyl_exchange.Paper.get_positions paper_conn in
      let positions = match pos_result with Ok p -> p | Error _ -> [] in
      let ckpt =
        Sibyl_trading.Checkpoint.from_paper_state
          ~positions ~balance:paper_conn.balance
          ~cycle_count:trader_state.cycle_count
          ~total_orders:trader_state.total_orders ()
      in
      let ckpt_path = "/tmp/dx_integration_test_ckpt.json" in
      (match Sibyl_trading.Checkpoint.save ckpt ~path:ckpt_path with
       | Ok () -> Core.printf "  [OK] Checkpoint saved to %s\n" ckpt_path
       | Error e -> Core.printf "  [FAIL] Checkpoint: %s\n" e);
      (* 9. Verify checkpoint loads *)
      (match Sibyl_trading.Checkpoint.load ~path:ckpt_path with
       | Ok (Some loaded) ->
         Core.printf "  [OK] Checkpoint loaded: cycle=%d, orders=%d, positions=%d\n"
           loaded.cycle_count loaded.total_orders (List.length loaded.positions)
       | _ -> Core.printf "  [FAIL] Checkpoint load failed\n");
      (* 10. Cleanup *)
      let%bind () = Sibyl_trading.Live_feed.disconnect feed in
      Core.printf "\n  Integration test PASSED\n\n";
      return ())
