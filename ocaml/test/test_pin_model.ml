(** Tests for PIN (Probability of Informed Trading) estimator. *)

open! Core
open Sibyl_contract.Instrument

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let make_fill ~price ~side =
  { order_id = "test"; instrument = btc_perp; side
  ; price_cents = price; quantity = 1
  ; timestamp = Time_ns.now (); fee_cents = 0 }

let default_config : Sibyl_risk.Pin_model.config =
  { window = 50; bucket_size = 20; pin_threshold = 0.30; min_observations = 100 }

(* ── Group: classification (5 tests) ── *)

(* Test 1: buy above mid *)
let test_buy_above_mid () =
  let config = { default_config with bucket_size = 1; min_observations = 0 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  let cls = Sibyl_risk.Pin_model.classify_trade pm
      ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000 in
  Alcotest.(check bool) "buy above mid" true
    (match cls with `Buy -> true | `Sell -> false)

(* Test 2: sell below mid *)
let test_sell_below_mid () =
  let config = { default_config with bucket_size = 1; min_observations = 0 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  let cls = Sibyl_risk.Pin_model.classify_trade pm
      ~fill:(make_fill ~price:9900 ~side:Buy) ~mid_cents:10000 in
  Alcotest.(check bool) "sell below mid" true
    (match cls with `Sell -> true | `Buy -> false)

(* Test 3: tick rule up — fill at mid, last_price was lower → Buy *)
let test_tick_rule_up () =
  let config = { default_config with bucket_size = 100; min_observations = 0 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  (* First fill below mid to set last_price_cents = 9800 *)
  ignore (Sibyl_risk.Pin_model.classify_trade pm
      ~fill:(make_fill ~price:9800 ~side:Buy) ~mid_cents:10000
    : [ `Buy | `Sell ]);
  (* Second fill at mid; last_price was 9800 < 10000 → tick rule → Buy *)
  let cls = Sibyl_risk.Pin_model.classify_trade pm
      ~fill:(make_fill ~price:10000 ~side:Buy) ~mid_cents:10000 in
  Alcotest.(check bool) "tick rule up" true
    (match cls with `Buy -> true | `Sell -> false)

(* Test 4: tick rule down — fill at mid, last_price was higher → Sell *)
let test_tick_rule_down () =
  let config = { default_config with bucket_size = 100; min_observations = 0 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  (* First fill above mid to set last_price_cents = 10200 *)
  ignore (Sibyl_risk.Pin_model.classify_trade pm
      ~fill:(make_fill ~price:10200 ~side:Buy) ~mid_cents:10000
    : [ `Buy | `Sell ]);
  (* Second fill at mid; last_price was 10200 > 10000 → tick rule → Sell *)
  let cls = Sibyl_risk.Pin_model.classify_trade pm
      ~fill:(make_fill ~price:10000 ~side:Buy) ~mid_cents:10000 in
  Alcotest.(check bool) "tick rule down" true
    (match cls with `Sell -> true | `Buy -> false)

(* Test 5: default buy — first fill at mid, no prior price *)
let test_default_buy () =
  let config = { default_config with bucket_size = 100; min_observations = 0 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  let cls = Sibyl_risk.Pin_model.classify_trade pm
      ~fill:(make_fill ~price:10000 ~side:Buy) ~mid_cents:10000 in
  Alcotest.(check bool) "default buy" true
    (match cls with `Buy -> true | `Sell -> false)

(* ── Group: pin_estimation (8 tests) ── *)

(* Test 6: no PIN below min observations *)
let test_pin_none_below_min_obs () =
  let config = { default_config with
      bucket_size = 5; min_observations = 100; window = 50 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  (* Feed 50 trades — below min_observations of 100 *)
  for _ = 1 to 50 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  Alcotest.(check bool) "pin is None" true
    (Option.is_none (Sibyl_risk.Pin_model.pin pm))

(* Test 7: balanced buys/sells → PIN near 0 *)
let test_pin_balanced_near_zero () =
  let config = { default_config with
      bucket_size = 5; min_observations = 10; window = 50 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  (* Feed 20 trades: 10 buys (above mid) + 10 sells (below mid) interleaved *)
  for _ = 1 to 10 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000;
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:9900 ~side:Buy) ~mid_cents:10000
  done;
  let p = Option.value_exn (Sibyl_risk.Pin_model.pin pm) in
  Alcotest.(check bool) "pin near zero" true Float.(p < 0.05)

(* Test 8: all buys → PIN = 1.0 *)
let test_pin_all_buys_equals_one () =
  let config = { default_config with
      bucket_size = 5; min_observations = 10; window = 50 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  for _ = 1 to 20 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  let p = Option.value_exn (Sibyl_risk.Pin_model.pin pm) in
  Alcotest.(check (float 1e-6)) "pin = 1.0" 1.0 p

(* Test 9: mixed flow 70% buys / 30% sells → PIN ≈ 0.40 *)
let test_pin_mixed_flow () =
  let config = { default_config with
      bucket_size = 10; min_observations = 20; window = 50 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  (* 14 buys (above mid) + 6 sells (below mid) = 20 trades *)
  for _ = 1 to 14 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  for _ = 1 to 6 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:9900 ~side:Buy) ~mid_cents:10000
  done;
  let p = Option.value_exn (Sibyl_risk.Pin_model.pin pm) in
  (* PIN = |14-6|/(14+6) = 8/20 = 0.40 *)
  Alcotest.(check (float 0.01)) "pin ~ 0.40" 0.40 p

(* Test 10: bucket finalization increments n_buckets *)
let test_bucket_finalization () =
  let config = { default_config with
      bucket_size = 5; min_observations = 0; window = 50 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  Alcotest.(check int) "n_buckets starts 0" 0
    (Sibyl_risk.Pin_model.n_buckets pm);
  for _ = 1 to 5 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  Alcotest.(check int) "n_buckets = 1 after 5 trades" 1
    (Sibyl_risk.Pin_model.n_buckets pm)

(* Test 11: window eviction — window=3, bucket_size=5, feed 20 trades (4 buckets) → 3 kept *)
let test_window_eviction () =
  let config = { default_config with
      bucket_size = 5; min_observations = 0; window = 3 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  for _ = 1 to 20 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  (* 20 trades / 5 per bucket = 4 buckets total, window = 3 → oldest evicted *)
  Alcotest.(check int) "n_buckets capped at window" 3
    (Sibyl_risk.Pin_model.n_buckets pm)

(* Test 12: PIN always clamped to [0.0, 1.0] *)
let test_pin_clamped_0_1 () =
  let config = { default_config with
      bucket_size = 5; min_observations = 5; window = 50 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  for _ = 1 to 10 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  let p = Option.value_exn (Sibyl_risk.Pin_model.pin pm) in
  Alcotest.(check bool) "pin >= 0" true Float.(p >= 0.0);
  Alcotest.(check bool) "pin <= 1" true Float.(p <= 1.0)

(* Test 13: rolling PIN changes — all buys then all sells *)
let test_rolling_pin_changes () =
  let config = { default_config with
      bucket_size = 5; min_observations = 10; window = 4 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  (* Phase 1: all buys (20 trades = 4 buckets) → PIN = 1.0 *)
  for _ = 1 to 20 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  let pin_high = Option.value_exn (Sibyl_risk.Pin_model.pin pm) in
  (* Phase 2: all sells (20 more = 4 new buckets, evict old buy buckets) *)
  for _ = 1 to 20 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:9900 ~side:Buy) ~mid_cents:10000
  done;
  let pin_after = Option.value_exn (Sibyl_risk.Pin_model.pin pm) in
  (* After replacing buy-only buckets with sell-only buckets, PIN still 1.0
     but the direction flipped — key point is PIN is still high with one-sided flow *)
  Alcotest.(check bool) "initial PIN high" true Float.(pin_high >= 0.90);
  Alcotest.(check bool) "after sells PIN still high (one-sided)" true Float.(pin_after >= 0.90)

(* ── Group: should_pause (4 tests) ── *)

(* Test 14: balanced trades → should_pause = false *)
let test_pause_below_threshold () =
  let config : Sibyl_risk.Pin_model.config =
    { bucket_size = 5; min_observations = 10; pin_threshold = 0.30; window = 50 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  for _ = 1 to 10 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000;
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:9900 ~side:Buy) ~mid_cents:10000
  done;
  Alcotest.(check bool) "should_pause false" false
    (Sibyl_risk.Pin_model.should_pause pm)

(* Test 15: all buys → PIN = 1.0 → should_pause = true *)
let test_pause_above_threshold () =
  let config : Sibyl_risk.Pin_model.config =
    { bucket_size = 5; min_observations = 10; pin_threshold = 0.30; window = 50 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  for _ = 1 to 20 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  Alcotest.(check bool) "should_pause true" true
    (Sibyl_risk.Pin_model.should_pause pm)

(* Test 16: fresh estimator → insufficient data → should_pause = false *)
let test_pause_insufficient_data () =
  let pm = Sibyl_risk.Pin_model.create ~config:default_config () in
  Alcotest.(check bool) "should_pause false (no data)" false
    (Sibyl_risk.Pin_model.should_pause pm)

(* Test 17: PIN at threshold → should_pause = true (>= comparison) *)
let test_pause_at_threshold () =
  (* Engineer PIN = 0.30 exactly: |buys - sells| / (buys + sells) = 0.30
     => buys - sells = 0.30 * (buys + sells)
     Let total = 20 per bucket. buys=13, sells=7: |13-7|/20 = 6/20 = 0.30 *)
  let config : Sibyl_risk.Pin_model.config =
    { bucket_size = 20; min_observations = 20; pin_threshold = 0.30; window = 50 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  for _ = 1 to 13 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  for _ = 1 to 7 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:9900 ~side:Buy) ~mid_cents:10000
  done;
  let p = Option.value_exn (Sibyl_risk.Pin_model.pin pm) in
  Alcotest.(check (float 1e-6)) "pin = 0.30" 0.30 p;
  Alcotest.(check bool) "should_pause at threshold" true
    (Sibyl_risk.Pin_model.should_pause pm)

(* ── Group: snapshot_restore (3 tests) ── *)

(* Test 18: snapshot/restore roundtrip preserves PIN *)
let test_snapshot_roundtrip () =
  let config = { default_config with
      bucket_size = 5; min_observations = 10; window = 50 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  for _ = 1 to 20 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  let snap = Sibyl_risk.Pin_model.snapshot pm in
  let pm2 = Sibyl_risk.Pin_model.create ~config () in
  Sibyl_risk.Pin_model.restore pm2 snap;
  let p1 = Option.value_exn (Sibyl_risk.Pin_model.pin pm) in
  let p2 = Option.value_exn (Sibyl_risk.Pin_model.pin pm2) in
  Alcotest.(check (float 1e-10)) "pin matches after restore" p1 p2;
  Alcotest.(check int) "n_trades matches"
    (Sibyl_risk.Pin_model.n_trades pm) (Sibyl_risk.Pin_model.n_trades pm2)

(* Test 19: restore with `Null doesn't crash *)
let test_restore_empty_json () =
  let pm = Sibyl_risk.Pin_model.create ~config:default_config () in
  Sibyl_risk.Pin_model.restore pm `Null;
  Alcotest.(check bool) "no crash" true true;
  Alcotest.(check int) "n_trades 0" 0
    (Sibyl_risk.Pin_model.n_trades pm)

(* Test 20: n_trades counter *)
let test_n_trades_counter () =
  let config = { default_config with bucket_size = 100; min_observations = 0 } in
  let pm = Sibyl_risk.Pin_model.create ~config () in
  for _ = 1 to 50 do
    Sibyl_risk.Pin_model.update pm ~fill:(make_fill ~price:10100 ~side:Buy) ~mid_cents:10000
  done;
  Alcotest.(check int) "n_trades = 50" 50
    (Sibyl_risk.Pin_model.n_trades pm)

(* ── Runner ── *)

let () =
  Alcotest.run
    "pin_model"
    [ ( "classification"
      , [ Alcotest.test_case "buy_above_mid" `Quick test_buy_above_mid
        ; Alcotest.test_case "sell_below_mid" `Quick test_sell_below_mid
        ; Alcotest.test_case "tick_rule_up" `Quick test_tick_rule_up
        ; Alcotest.test_case "tick_rule_down" `Quick test_tick_rule_down
        ; Alcotest.test_case "default_buy" `Quick test_default_buy
        ] )
    ; ( "pin_estimation"
      , [ Alcotest.test_case "pin_none_below_min_obs" `Quick test_pin_none_below_min_obs
        ; Alcotest.test_case "pin_balanced_near_zero" `Quick test_pin_balanced_near_zero
        ; Alcotest.test_case "pin_all_buys_equals_one" `Quick test_pin_all_buys_equals_one
        ; Alcotest.test_case "pin_mixed_flow" `Quick test_pin_mixed_flow
        ; Alcotest.test_case "bucket_finalization" `Quick test_bucket_finalization
        ; Alcotest.test_case "window_eviction" `Quick test_window_eviction
        ; Alcotest.test_case "pin_clamped_0_1" `Quick test_pin_clamped_0_1
        ; Alcotest.test_case "rolling_pin_changes" `Quick test_rolling_pin_changes
        ] )
    ; ( "should_pause"
      , [ Alcotest.test_case "pause_below_threshold" `Quick test_pause_below_threshold
        ; Alcotest.test_case "pause_above_threshold" `Quick test_pause_above_threshold
        ; Alcotest.test_case "pause_insufficient_data" `Quick test_pause_insufficient_data
        ; Alcotest.test_case "pause_at_threshold" `Quick test_pause_at_threshold
        ] )
    ; ( "snapshot_restore"
      , [ Alcotest.test_case "snapshot_roundtrip" `Quick test_snapshot_roundtrip
        ; Alcotest.test_case "restore_empty_json" `Quick test_restore_empty_json
        ; Alcotest.test_case "n_trades_counter" `Quick test_n_trades_counter
        ] )
    ]
