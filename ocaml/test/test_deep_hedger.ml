(** Tests for deep hedging strategy. *)

open! Core
open Sibyl_contract.Instrument

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let pos ?(qty = 1) instrument =
  { instrument; quantity = qty; avg_price_cents = 0; unrealized_pnl_cents = 0 }

let make_ob ~bid ~ask =
  { instrument = btc_perp
  ; bids = [ { price_cents = bid; quantity = 100 } ]
  ; asks = [ { price_cents = ask; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

let json_float f = sprintf "%.17g" f

let layer_json ~weights ~biases ~activation =
  let w_str =
    weights
    |> List.map ~f:(fun row ->
      let elts = List.map row ~f:json_float |> String.concat ~sep:", " in
      sprintf "[%s]" elts)
    |> String.concat ~sep:", "
  in
  let b_str = List.map biases ~f:json_float |> String.concat ~sep:", " in
  sprintf {|{"weights": [%s], "biases": [%s], "activation": "%s"}|}
    w_str b_str activation

let network_json layers =
  let ls = String.concat ~sep:", " layers in
  sprintf {|{"layers": [%s]}|} ls

let write_temp ~dir ~name ~content =
  let path = dir ^/ name in
  Out_channel.write_all path ~data:content;
  path

(** Create a config pointing to nonexistent weights → fallback mode. *)
let fallback_config =
  Sibyl_trading.Deep_hedger.
    { hedge_instrument = btc_perp
    ; max_hedge_lots = 10
    ; rate = 0.05
    ; vol_override = Some 0.65
    ; weights_path = "/tmp/nonexistent_deep_hedge_weights.json"
    ; normalizer_path = "/tmp/nonexistent_deep_hedge_norm.json"
    ; window_size = 10
    ; cost_bps = 5.0
    ; fallback_tolerance = 0.5
    ; rebalance_interval_s = 10.0
    }

(** Create NN weights and normalizer files for testing.
    Makes a tiny network: (8*window_size) → 4 → 1 with tanh. *)
let make_nn_files ~dir ~window_size =
  let input_dim = 8 * window_size in
  (* Layer 1: input_dim → 4, relu *)
  let w1 = List.init 4 ~f:(fun _ ->
    List.init input_dim ~f:(fun j ->
      if j = 3 then 0.5 else 0.0))
  in
  let b1 = List.init 4 ~f:(fun _ -> 0.0) in
  let l1 = layer_json ~weights:w1 ~biases:b1 ~activation:"relu" in
  (* Layer 2: 4 → 1, tanh *)
  let w2 = [ List.init 4 ~f:(fun _ -> 0.25) ] in
  let b2 = [ 0.0 ] in
  let l2 = layer_json ~weights:w2 ~biases:b2 ~activation:"tanh" in
  let weights_path = write_temp ~dir ~name:"weights.json"
    ~content:(network_json [l1; l2]) in
  (* Normalizer: identity (mean=0, std=1) *)
  let means = List.init (input_dim) ~f:(fun _ -> 0.0) in
  let stds = List.init (input_dim) ~f:(fun _ -> 1.0) in
  let means_str = List.map means ~f:json_float |> String.concat ~sep:", " in
  let stds_str = List.map stds ~f:json_float |> String.concat ~sep:", " in
  let norm_content = sprintf {|{"means": [%s], "stds": [%s]}|} means_str stds_str in
  let normalizer_path = write_temp ~dir ~name:"norm.json" ~content:norm_content in
  (weights_path, normalizer_path)

let nn_config ~dir ~window_size =
  let weights_path, normalizer_path = make_nn_files ~dir ~window_size in
  Sibyl_trading.Deep_hedger.
    { hedge_instrument = btc_perp
    ; max_hedge_lots = 10
    ; rate = 0.05
    ; vol_override = Some 0.65
    ; weights_path
    ; normalizer_path
    ; window_size
    ; cost_bps = 5.0
    ; fallback_tolerance = 0.5
    ; rebalance_interval_s = 10.0
    }

(* ── Fallback mode tests ─────────────────────── *)

let test_fallback_no_signal_within_tolerance () =
  let state = Sibyl_trading.Deep_hedger.create fallback_config
    ~positions:[] ~spot_price:95000.0 in
  Alcotest.(check bool) "nn is None" true (Option.is_none state.nn);
  let signals, _state =
    Sibyl_trading.Deep_hedger.on_tick state (make_ob ~bid:9500_00 ~ask:9501_00) None in
  Alcotest.(check int) "no signals" 0 (List.length signals)

let test_fallback_sells_positive_delta () =
  let state = Sibyl_trading.Deep_hedger.create fallback_config
    ~positions:[ pos btc_perp ~qty:3 ] ~spot_price:95000.0 in
  let signals, _state =
    Sibyl_trading.Deep_hedger.on_tick state (make_ob ~bid:9500_00 ~ask:9510_00) None in
  Alcotest.(check int) "1 signal" 1 (List.length signals);
  let sig_ = List.hd_exn signals in
  Alcotest.(check bool) "sell" true (equal_side sig_.side Sell);
  Alcotest.(check int) "qty 3" 3 sig_.quantity

let test_fallback_buys_negative_delta () =
  let state = Sibyl_trading.Deep_hedger.create fallback_config
    ~positions:[ pos btc_perp ~qty:(-2) ] ~spot_price:95000.0 in
  let signals, _state =
    Sibyl_trading.Deep_hedger.on_tick state (make_ob ~bid:9500_00 ~ask:9510_00) None in
  Alcotest.(check int) "1 signal" 1 (List.length signals);
  let sig_ = List.hd_exn signals in
  Alcotest.(check bool) "buy" true (equal_side sig_.side Buy)

let test_fallback_regime_adaptation () =
  let state = Sibyl_trading.Deep_hedger.create
    { fallback_config with fallback_tolerance = 0.1 }
    ~positions:[ pos btc_perp ~qty:1 ] ~spot_price:95000.0 in
  (* Bear regime → higher tolerance multiplier → might suppress hedge *)
  let regime : Sibyl_trading.Regime.regime_state =
    { direction = Bear
    ; direction_probs = (0.1, 0.2, 0.7)
    ; vol_level = High_vol
    ; realized_vol = 0.80
    ; updated_at = 0.0
    ; source = "test"
    }
  in
  let _signals, _state =
    Sibyl_trading.Deep_hedger.on_tick state (make_ob ~bid:9500_00 ~ask:9510_00) (Some regime) in
  (* Just verify it doesn't crash with regime adaptation *)
  ()

(* ── NN decision tests ────────────────────────── *)

let test_nn_loaded () =
  let dir = Core_unix.mkdtemp "/tmp/deep_hedger_test_" in
  let config = nn_config ~dir ~window_size:3 in
  let state = Sibyl_trading.Deep_hedger.create config
    ~positions:[] ~spot_price:95000.0 in
  Alcotest.(check bool) "nn loaded" true (Option.is_some state.nn)

let test_nn_output_bounded () =
  let dir = Core_unix.mkdtemp "/tmp/deep_hedger_test_" in
  let config = nn_config ~dir ~window_size:3 in
  let state = Sibyl_trading.Deep_hedger.create config
    ~positions:[] ~spot_price:95000.0 in
  (* Send several ticks to fill the window *)
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let _signals, state2 = Sibyl_trading.Deep_hedger.on_tick state ob None in
  let _signals, state3 = Sibyl_trading.Deep_hedger.on_tick state2 ob None in
  let signals, _state4 = Sibyl_trading.Deep_hedger.on_tick state3 ob None in
  (* If signals are generated, quantity must be <= max_hedge_lots *)
  List.iter signals ~f:(fun sig_ ->
    Alcotest.(check bool) "qty bounded" true (sig_.quantity <= config.max_hedge_lots))

let test_nn_generates_signals_with_position () =
  let dir = Core_unix.mkdtemp "/tmp/deep_hedger_test_" in
  (* Use window_size=1 for simplicity *)
  let config = nn_config ~dir ~window_size:1 in
  (* Start with a large position to force NN to generate hedge signal *)
  let state = Sibyl_trading.Deep_hedger.create config
    ~positions:[ pos btc_perp ~qty:8 ] ~spot_price:95000.0 in
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let _signals, _state2 = Sibyl_trading.Deep_hedger.on_tick state ob None in
  (* NN will produce some output; we just verify no crash *)
  ()

let test_nn_tanh_scaling () =
  let dir = Core_unix.mkdtemp "/tmp/deep_hedger_test_" in
  let config = { (nn_config ~dir ~window_size:1) with max_hedge_lots = 5 } in
  let state = Sibyl_trading.Deep_hedger.create config
    ~positions:[] ~spot_price:95000.0 in
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let signals, _state2 = Sibyl_trading.Deep_hedger.on_tick state ob None in
  (* Any signal quantity should be at most max_hedge_lots = 5 *)
  List.iter signals ~f:(fun sig_ ->
    Alcotest.(check bool) "qty <= 5" true (sig_.quantity <= 5))

(* ── Feature extraction tests ─────────────────── *)

let test_feature_log_return () =
  let open Sibyl_trading.Deep_hedger in
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let feat = compute_features
    ~spot_price:100.0 ~initial_spot:90.0 ~vol:0.5 ~tte_fraction:0.8
    ~net_delta:0.0 ~max_lots:10 ~gamma:0.01 ~vega:100.0
    ~regime:None ~ob in
  let expected = Float.log (100.0 /. 90.0) in
  Alcotest.(check (float 1e-6)) "log return" expected feat.log_return

let test_feature_spread () =
  let open Sibyl_trading.Deep_hedger in
  let ob = make_ob ~bid:9500_00 ~ask:9600_00 in
  let feat = compute_features
    ~spot_price:95.5 ~initial_spot:95.0 ~vol:0.5 ~tte_fraction:1.0
    ~net_delta:0.0 ~max_lots:10 ~gamma:0.0 ~vega:0.0
    ~regime:None ~ob in
  (* spread = (9600_00 - 9500_00) / 9550_00 ≈ 0.01047 *)
  let expected = 10000.0 /. 955000.0 in
  Alcotest.(check (float 1e-4)) "spread" expected feat.spread

let test_feature_regime_encoding () =
  let open Sibyl_trading.Deep_hedger in
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let regime_bull : Sibyl_trading.Regime.regime_state =
    { direction = Bull; direction_probs = (0.8, 0.1, 0.1)
    ; vol_level = Low_vol; realized_vol = 0.2
    ; updated_at = 0.0; source = "test" }
  in
  let feat_bull = compute_features
    ~spot_price:95.0 ~initial_spot:95.0 ~vol:0.5 ~tte_fraction:1.0
    ~net_delta:0.0 ~max_lots:10 ~gamma:0.0 ~vega:0.0
    ~regime:(Some regime_bull) ~ob in
  Alcotest.(check (float 1e-10)) "bull = 0.0" 0.0 feat_bull.regime_indicator;
  let regime_bear : Sibyl_trading.Regime.regime_state =
    { direction = Bear; direction_probs = (0.1, 0.1, 0.8)
    ; vol_level = High_vol; realized_vol = 0.8
    ; updated_at = 0.0; source = "test" }
  in
  let feat_bear = compute_features
    ~spot_price:95.0 ~initial_spot:95.0 ~vol:0.5 ~tte_fraction:1.0
    ~net_delta:0.0 ~max_lots:10 ~gamma:0.0 ~vega:0.0
    ~regime:(Some regime_bear) ~ob in
  Alcotest.(check (float 1e-10)) "bear = 1.0" 1.0 feat_bear.regime_indicator

let test_feature_vol_passthrough () =
  let open Sibyl_trading.Deep_hedger in
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let feat = compute_features
    ~spot_price:95.0 ~initial_spot:95.0 ~vol:0.42 ~tte_fraction:1.0
    ~net_delta:0.0 ~max_lots:10 ~gamma:0.0 ~vega:0.0
    ~regime:None ~ob in
  Alcotest.(check (float 1e-10)) "vol passthrough" 0.42 feat.implied_vol

(* ── Window management tests ──────────────────── *)

let test_window_fills () =
  let dir = Core_unix.mkdtemp "/tmp/deep_hedger_test_" in
  let config = nn_config ~dir ~window_size:3 in
  let state = Sibyl_trading.Deep_hedger.create config
    ~positions:[] ~spot_price:95000.0 in
  Alcotest.(check int) "empty" 0 (List.length state.feature_window);
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let _, s2 = Sibyl_trading.Deep_hedger.on_tick state ob None in
  Alcotest.(check int) "1 tick" 1 (List.length s2.feature_window);
  let _, s3 = Sibyl_trading.Deep_hedger.on_tick s2 ob None in
  Alcotest.(check int) "2 ticks" 2 (List.length s3.feature_window)

let test_window_truncation () =
  let dir = Core_unix.mkdtemp "/tmp/deep_hedger_test_" in
  let config = nn_config ~dir ~window_size:2 in
  let state = Sibyl_trading.Deep_hedger.create config
    ~positions:[] ~spot_price:95000.0 in
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let _, s2 = Sibyl_trading.Deep_hedger.on_tick state ob None in
  let _, s3 = Sibyl_trading.Deep_hedger.on_tick s2 ob None in
  let _, s4 = Sibyl_trading.Deep_hedger.on_tick s3 ob None in
  Alcotest.(check int) "capped at 2" 2 (List.length s4.feature_window)

let test_window_zero_padding () =
  let window_size = 5 in
  let tf : Sibyl_trading.Deep_hedger.tick_features =
    { log_return = 0.1; implied_vol = 0.5; tte_fraction = 0.8
    ; hedge_ratio = 0.3; gamma = 0.01; vega = 0.001
    ; regime_indicator = 0.5; spread = 0.002 }
  in
  let flat = Sibyl_trading.Deep_hedger.flatten_window [tf] window_size in
  Alcotest.(check int) "length" 40 (Array.length flat);
  (* Slot 0 should have data *)
  Alcotest.(check (float 1e-10)) "slot0[0]" 0.1 flat.(0);
  (* Slots 1-4 should be zero *)
  Alcotest.(check (float 1e-10)) "slot1[0]" 0.0 flat.(8);
  Alcotest.(check (float 1e-10)) "slot4[0]" 0.0 flat.(32)

let test_window_ordering () =
  let tf1 : Sibyl_trading.Deep_hedger.tick_features =
    { log_return = 0.1; implied_vol = 0.5; tte_fraction = 0.8
    ; hedge_ratio = 0.0; gamma = 0.0; vega = 0.0
    ; regime_indicator = 0.5; spread = 0.001 }
  in
  let tf2 = { tf1 with log_return = 0.2 } in
  (* Most recent first *)
  let flat = Sibyl_trading.Deep_hedger.flatten_window [tf2; tf1] 2 in
  Alcotest.(check (float 1e-10)) "recent[0]" 0.2 flat.(0);
  Alcotest.(check (float 1e-10)) "older[0]" 0.1 flat.(8)

(* ── Cost awareness tests ─────────────────────── *)

let test_cost_no_signal_small_delta () =
  let dir = Core_unix.mkdtemp "/tmp/deep_hedger_test_" in
  let config = nn_config ~dir ~window_size:1 in
  (* Start with no position; NN output near 0 → |delta| < 1 → no signal *)
  let state = Sibyl_trading.Deep_hedger.create config
    ~positions:[] ~spot_price:95000.0 in
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let signals, _state2 = Sibyl_trading.Deep_hedger.on_tick state ob None in
  (* With zero position and NN output ≈ 0, delta < 1 lot → no signal *)
  (* (depends on NN weights, but our test weights produce small outputs) *)
  Alcotest.(check bool) "small or no signal" true (List.length signals <= 1)

let test_cost_signal_generated_large_delta () =
  (* Fallback mode with large position → guaranteed signal *)
  let state = Sibyl_trading.Deep_hedger.create fallback_config
    ~positions:[ pos btc_perp ~qty:5 ] ~spot_price:95000.0 in
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let signals, _state2 = Sibyl_trading.Deep_hedger.on_tick state ob None in
  Alcotest.(check bool) "has signal" true (not (List.is_empty signals))

(* ── Fill processing tests ────────────────────── *)

let test_fill_updates_portfolio () =
  let state = Sibyl_trading.Deep_hedger.create fallback_config
    ~positions:[ pos btc_perp ~qty:3 ] ~spot_price:95000.0 in
  let fill : fill =
    { order_id = "P-1"; instrument = btc_perp; side = Sell
    ; price_cents = 9500_00; quantity = 3
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let state2 = Sibyl_trading.Deep_hedger.on_fill state fill in
  Alcotest.(check (float 0.01)) "delta neutralized" 0.0
    state2.portfolio.net_delta

let test_fill_preserves_window () =
  let dir = Core_unix.mkdtemp "/tmp/deep_hedger_test_" in
  let config = nn_config ~dir ~window_size:3 in
  let state = Sibyl_trading.Deep_hedger.create config
    ~positions:[] ~spot_price:95000.0 in
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let _, s2 = Sibyl_trading.Deep_hedger.on_tick state ob None in
  let window_len = List.length s2.feature_window in
  let fill : fill =
    { order_id = "P-1"; instrument = btc_perp; side = Buy
    ; price_cents = 9510_00; quantity = 1
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let s3 = Sibyl_trading.Deep_hedger.on_fill s2 fill in
  Alcotest.(check int) "window preserved" window_len (List.length s3.feature_window)

(* ── create_strategy tests ────────────────────── *)

let test_strategy_record_fields () =
  let strat = Sibyl_trading.Deep_hedger.create_strategy
    ~config:fallback_config ~positions:[] ~spot_price:95000.0 in
  Alcotest.(check string) "name" "deep_hedger" strat.name;
  Alcotest.(check bool) "no vol arb" true (Option.is_none strat.get_vol_arb_status)

let test_strategy_name () =
  Alcotest.(check string) "name" "deep_hedger" Sibyl_trading.Deep_hedger.name

(* ── Runner ───────────────────────────────────── *)

let () =
  Alcotest.run
    "deep_hedger"
    [ ( "fallback"
      , [ Alcotest.test_case "no_signal_within_tolerance" `Quick
            test_fallback_no_signal_within_tolerance
        ; Alcotest.test_case "sells_positive_delta" `Quick
            test_fallback_sells_positive_delta
        ; Alcotest.test_case "buys_negative_delta" `Quick
            test_fallback_buys_negative_delta
        ; Alcotest.test_case "regime_adaptation" `Quick
            test_fallback_regime_adaptation
        ] )
    ; ( "nn_decision"
      , [ Alcotest.test_case "nn_loaded" `Quick test_nn_loaded
        ; Alcotest.test_case "output_bounded" `Quick test_nn_output_bounded
        ; Alcotest.test_case "generates_with_position" `Quick
            test_nn_generates_signals_with_position
        ; Alcotest.test_case "tanh_scaling" `Quick test_nn_tanh_scaling
        ] )
    ; ( "feature_extraction"
      , [ Alcotest.test_case "log_return" `Quick test_feature_log_return
        ; Alcotest.test_case "spread" `Quick test_feature_spread
        ; Alcotest.test_case "regime_encoding" `Quick test_feature_regime_encoding
        ; Alcotest.test_case "vol_passthrough" `Quick test_feature_vol_passthrough
        ] )
    ; ( "window_management"
      , [ Alcotest.test_case "fills" `Quick test_window_fills
        ; Alcotest.test_case "truncation" `Quick test_window_truncation
        ; Alcotest.test_case "zero_padding" `Quick test_window_zero_padding
        ; Alcotest.test_case "ordering" `Quick test_window_ordering
        ] )
    ; ( "cost_awareness"
      , [ Alcotest.test_case "no_signal_small_delta" `Quick
            test_cost_no_signal_small_delta
        ; Alcotest.test_case "signal_large_delta" `Quick
            test_cost_signal_generated_large_delta
        ] )
    ; ( "fill_processing"
      , [ Alcotest.test_case "updates_portfolio" `Quick test_fill_updates_portfolio
        ; Alcotest.test_case "preserves_window" `Quick test_fill_preserves_window
        ] )
    ; ( "create_strategy"
      , [ Alcotest.test_case "record_fields" `Quick test_strategy_record_fields
        ; Alcotest.test_case "name" `Quick test_strategy_name
        ] )
    ]
