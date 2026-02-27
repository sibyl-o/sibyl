(** Tests for Avellaneda-Stoikov market maker strategy. *)

open! Core
open Sibyl_contract.Instrument

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let eth_perp =
  Future
    { underlying = "ETH"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let default_config =
  Sibyl_trading.Market_maker.default_config_for_instrument btc_perp

let make_ob ?(inst = btc_perp) ~bid ~ask () =
  { instrument = inst
  ; bids = [ { price_cents = bid; quantity = 100 } ]
  ; asks = [ { price_cents = ask; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

let make_fill ?(inst = btc_perp) ~side ~price ~qty () =
  { order_id = "test"; instrument = inst; side; price_cents = price
  ; quantity = qty; timestamp = Time_ns.now (); fee_cents = 0 }

(** Helper: create state with mid and half-elapsed session. *)
let state_with_mid ?(config = default_config) ?(inventory = 0) () =
  let state = Sibyl_trading.Market_maker.create config in
  state.mid_price_cents <- 9500000;
  state.inventory <- inventory;
  state.session_start <- Time_ns.sub (Time_ns.now ()) (Time_ns.Span.of_sec 1800.0);
  state

(* ══════════════════════════════════════════════════════════
   Group 1: reservation_price (5 tests)
   ══════════════════════════════════════════════════════════ *)

let test_reservation_at_zero_inventory () =
  let state = state_with_mid () in
  let r = Sibyl_trading.Market_maker.reservation_price state in
  let mid_f = Float.of_int state.mid_price_cents /. 100.0 in
  Alcotest.(check (float 0.01)) "reservation = mid at q=0" mid_f r

let test_reservation_long_shifts_down () =
  let state = state_with_mid ~inventory:5 () in
  let r = Sibyl_trading.Market_maker.reservation_price state in
  let mid_f = Float.of_int state.mid_price_cents /. 100.0 in
  Alcotest.(check bool) "reservation < mid when long" true Float.(r < mid_f)

let test_reservation_short_shifts_up () =
  let state = state_with_mid ~inventory:(-5) () in
  let r = Sibyl_trading.Market_maker.reservation_price state in
  let mid_f = Float.of_int state.mid_price_cents /. 100.0 in
  Alcotest.(check bool) "reservation > mid when short" true Float.(r > mid_f)

let test_reservation_symmetry () =
  let state_long = state_with_mid ~inventory:5 () in
  let state_short = state_with_mid ~inventory:(-5) () in
  let mid_f = Float.of_int 9500000 /. 100.0 in
  let r_long = Sibyl_trading.Market_maker.reservation_price state_long in
  let r_short = Sibyl_trading.Market_maker.reservation_price state_short in
  let shift_long = Float.abs (mid_f -. r_long) in
  let shift_short = Float.abs (r_short -. mid_f) in
  Alcotest.(check (float 0.01)) "symmetric shifts" shift_long shift_short

let test_reservation_gamma_sensitivity () =
  let low_gamma = { default_config with gamma = 0.001 } in
  let high_gamma = { default_config with gamma = 0.01 } in
  let s_low = state_with_mid ~config:low_gamma ~inventory:5 () in
  let s_high = state_with_mid ~config:high_gamma ~inventory:5 () in
  let mid_f = Float.of_int 9500000 /. 100.0 in
  let shift_low = Float.abs (mid_f -. Sibyl_trading.Market_maker.reservation_price s_low) in
  let shift_high = Float.abs (mid_f -. Sibyl_trading.Market_maker.reservation_price s_high) in
  Alcotest.(check bool) "higher gamma → larger shift" true Float.(shift_high > shift_low)

(* ══════════════════════════════════════════════════════════
   Group 2: optimal_spread (5 tests)
   ══════════════════════════════════════════════════════════ *)

let test_spread_positive () =
  let state = state_with_mid () in
  let hs = Sibyl_trading.Market_maker.optimal_half_spread state in
  Alcotest.(check bool) "half-spread > 0" true Float.(hs > 0.0)

let test_spread_wider_with_higher_gamma () =
  (* A-S half-spread: (γ·σ²·τ + (2/γ)·ln(1+γ/k))/2.
     The relationship is non-monotonic. At high gamma where γ·σ²·τ dominates
     the ln term, the spread widens with gamma. Use gamma=5.0 vs 10.0. *)
  let low = { default_config with gamma = 5.0; sigma = 2.0 } in
  let high = { default_config with gamma = 10.0; sigma = 2.0 } in
  let s_low = state_with_mid ~config:low () in
  let s_high = state_with_mid ~config:high () in
  let hs_low = Sibyl_trading.Market_maker.optimal_half_spread s_low in
  let hs_high = Sibyl_trading.Market_maker.optimal_half_spread s_high in
  Alcotest.(check bool) "higher gamma → wider spread" true Float.(hs_high > hs_low)

let test_spread_wider_with_higher_sigma () =
  let low = { default_config with sigma = 0.3 } in
  let high = { default_config with sigma = 0.8 } in
  let s_low = state_with_mid ~config:low () in
  let s_high = state_with_mid ~config:high () in
  let hs_low = Sibyl_trading.Market_maker.optimal_half_spread s_low in
  let hs_high = Sibyl_trading.Market_maker.optimal_half_spread s_high in
  Alcotest.(check bool) "higher sigma → wider spread" true Float.(hs_high > hs_low)

let test_spread_floor () =
  let cfg = { default_config with gamma = 0.0001; sigma = 0.001; min_spread_cents = 200 } in
  let state = state_with_mid ~config:cfg () in
  let hs = Sibyl_trading.Market_maker.optimal_half_spread state in
  let floor = Float.of_int cfg.min_spread_cents /. 200.0 in
  Alcotest.(check bool) "spread >= floor" true Float.(hs >= floor)

let test_spread_narrows_near_horizon () =
  (* tau near 0: set session_start far in the past so almost no time left *)
  let state_early = state_with_mid () in
  (* half session elapsed → tau ~= 0.5 *)
  let state_late = Sibyl_trading.Market_maker.create default_config in
  state_late.mid_price_cents <- 9500000;
  (* Set session_start so that elapsed ≈ horizon *)
  state_late.session_start <-
    Time_ns.sub (Time_ns.now ()) (Time_ns.Span.of_sec (default_config.horizon_s -. 1.0));
  let hs_early = Sibyl_trading.Market_maker.optimal_half_spread state_early in
  let hs_late = Sibyl_trading.Market_maker.optimal_half_spread state_late in
  Alcotest.(check bool) "spread narrows near horizon" true Float.(hs_late < hs_early)

(* ══════════════════════════════════════════════════════════
   Group 3: signal_generation (10 tests)
   ══════════════════════════════════════════════════════════ *)

let test_two_sided_quotes () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  Alcotest.(check int) "2 signals at zero inv" 2 (List.length signals)

let test_bid_below_ask () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  let bid_sig = List.hd_exn signals in
  let ask_sig = List.last_exn signals in
  Alcotest.(check bool) "bid < ask" true (bid_sig.price_cents < ask_sig.price_cents)

let test_signals_reference_correct_instrument () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  List.iter signals ~f:(fun s ->
    Alcotest.(check bool) "instrument matches"
      true ([%compare.equal: instrument] s.instrument btc_perp))

let test_signals_reason_string () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  List.iter signals ~f:(fun s ->
    Alcotest.(check bool) "reason contains market_maker"
      true (String.is_substring s.reason ~substring:"market_maker"))

let test_quantity_is_one () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  List.iter signals ~f:(fun s ->
    Alcotest.(check int) "quantity = 1" 1 s.quantity)

let test_empty_orderbook_no_signals () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let ob =
    { instrument = btc_perp; bids = []; asks = []
    ; timestamp = Time_ns.now () }
  in
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  Alcotest.(check int) "empty ob → no signals" 0 (List.length signals)

let test_mid_price_updated () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let _signals = Sibyl_trading.Market_maker.on_tick state ob in
  (* mid = (9499000 + 9501000) / 2 = 9500000 *)
  Alcotest.(check int) "mid updated" 9500000 state.mid_price_cents

let test_paused_no_signals () =
  let state = Sibyl_trading.Market_maker.create default_config in
  (* Do a first tick to initialize session *)
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let _signals = Sibyl_trading.Market_maker.on_tick state ob in
  Sibyl_trading.Market_maker.set_paused state true;
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  Alcotest.(check int) "paused → no signals" 0 (List.length signals)

let test_wrong_instrument_no_signals () =
  (* create_strategy filters for btc_perp, pass eth orderbooks *)
  let strat = Sibyl_trading.Market_maker.create_strategy ~config:default_config () in
  let eth_ob = make_ob ~inst:eth_perp ~bid:350000 ~ask:351000 () in
  let signals = strat.on_tick [ eth_ob ] None in
  Alcotest.(check int) "wrong instrument → no signals" 0 (List.length signals)

let test_bid_ask_symmetric_at_zero_inventory () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  let bid_sig = List.hd_exn signals in
  let ask_sig = List.last_exn signals in
  let mid = 9500000 in
  let bid_dist = mid - bid_sig.price_cents in
  let ask_dist = ask_sig.price_cents - mid in
  Alcotest.(check bool) "|mid - bid| ≈ |ask - mid| within 1 cent"
    true (Int.abs (bid_dist - ask_dist) <= 1)

(* ══════════════════════════════════════════════════════════
   Group 4: inventory_management (8 tests)
   ══════════════════════════════════════════════════════════ *)

let test_fill_updates_inventory () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let fill = make_fill ~side:Buy ~price:9500000 ~qty:3 () in
  Sibyl_trading.Market_maker.on_fill state fill;
  Alcotest.(check int) "inventory = 3 after buy" 3 state.inventory

let test_sell_fill_decrements () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let fill = make_fill ~side:Sell ~price:9500000 ~qty:2 () in
  Sibyl_trading.Market_maker.on_fill state fill;
  Alcotest.(check int) "inventory = -2 after sell" (-2) state.inventory

let test_inventory_clamped_at_max () =
  let cfg = { default_config with max_position = 5 } in
  let state = Sibyl_trading.Market_maker.create cfg in
  state.inventory <- 5;
  let fill = make_fill ~side:Buy ~price:9500000 ~qty:3 () in
  Sibyl_trading.Market_maker.on_fill state fill;
  Alcotest.(check int) "clamped at max" 5 state.inventory

let test_at_max_long_only_ask () =
  let cfg = { default_config with max_position = 5 } in
  let state = Sibyl_trading.Market_maker.create cfg in
  state.inventory <- 5;
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  Alcotest.(check int) "1 signal at max long" 1 (List.length signals);
  let sig_ = List.hd_exn signals in
  Alcotest.(check bool) "sell only" true (equal_side sig_.side Sell)

let test_at_max_short_only_bid () =
  let cfg = { default_config with max_position = 5 } in
  let state = Sibyl_trading.Market_maker.create cfg in
  state.inventory <- -5;
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  Alcotest.(check int) "1 signal at max short" 1 (List.length signals);
  let sig_ = List.hd_exn signals in
  Alcotest.(check bool) "buy only" true (equal_side sig_.side Buy)

let test_skew_shifts_quotes () =
  (* With inventory=3, skew shifts both quotes down compared to inventory=0 *)
  let state_zero = Sibyl_trading.Market_maker.create default_config in
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals_zero = Sibyl_trading.Market_maker.on_tick state_zero ob in
  let bid_zero = (List.hd_exn signals_zero).price_cents in
  let ask_zero = (List.last_exn signals_zero).price_cents in
  let state_long = Sibyl_trading.Market_maker.create default_config in
  state_long.inventory <- 3;
  (* Re-initialize session to match *)
  state_long.session_start <- state_zero.session_start;
  let signals_long = Sibyl_trading.Market_maker.on_tick state_long ob in
  let bid_long = (List.hd_exn signals_long).price_cents in
  let ask_long = (List.last_exn signals_long).price_cents in
  (* Both bid and ask should be shifted down when long *)
  Alcotest.(check bool) "bid shifted down" true (bid_long < bid_zero);
  Alcotest.(check bool) "ask shifted down" true (ask_long < ask_zero)

let test_zero_inventory_no_skew () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals = Sibyl_trading.Market_maker.on_tick state ob in
  let bid = (List.hd_exn signals).price_cents in
  let ask = (List.last_exn signals).price_cents in
  let r = Sibyl_trading.Market_maker.reservation_price state in
  let r_cents = Float.to_int (r *. 100.0) in
  let bid_dist = r_cents - bid in
  let ask_dist = ask - r_cents in
  Alcotest.(check bool) "symmetric around reservation" true (Int.abs (bid_dist - ask_dist) <= 1)

let test_inventory_from_multiple_fills () =
  let state = Sibyl_trading.Market_maker.create default_config in
  Sibyl_trading.Market_maker.on_fill state (make_fill ~side:Buy ~price:9500000 ~qty:1 ());
  Sibyl_trading.Market_maker.on_fill state (make_fill ~side:Buy ~price:9500000 ~qty:1 ());
  Sibyl_trading.Market_maker.on_fill state (make_fill ~side:Buy ~price:9500000 ~qty:1 ());
  Sibyl_trading.Market_maker.on_fill state (make_fill ~side:Sell ~price:9500000 ~qty:1 ());
  Alcotest.(check int) "3 buys - 1 sell = 2" 2 state.inventory

(* ══════════════════════════════════════════════════════════
   Group 5: adverse_selection (4 tests)
   ══════════════════════════════════════════════════════════ *)

let test_no_adverse_initially () =
  let state = Sibyl_trading.Market_maker.create default_config in
  let ratio = Sibyl_trading.Market_maker.adverse_ratio state in
  Alcotest.(check (float 0.001)) "adverse ratio = 0" 0.0 ratio

let test_adverse_detected () =
  let state = Sibyl_trading.Market_maker.create default_config in
  (* Set mid at fill time *)
  state.mid_price_cents <- 9500000;
  (* Record a buy fill with timestamp in the past (> eval_delay) *)
  let fill_time = Time_ns.sub (Time_ns.now ()) (Time_ns.Span.of_sec 10.0) in
  let fr : Sibyl_trading.Market_maker.fill_record =
    { timestamp = fill_time
    ; side = Buy
    ; mid_at_fill_cents = 9500000
    ; evaluated = false
    }
  in
  state.recent_fills <- [ fr ];
  (* Price dropped significantly: > 30 bps down = adverse for a buy *)
  (* 30 bps of 9500000 = 28500 cents. Set mid lower by 30000 cents *)
  state.mid_price_cents <- 9500000 - 30000;
  Sibyl_trading.Market_maker.evaluate_adverse state ~now:(Time_ns.now ());
  Alcotest.(check int) "adverse count = 1" 1 state.adverse_count;
  Alcotest.(check int) "total evaluated = 1" 1 state.total_evaluated

let test_non_adverse_fill () =
  let state = Sibyl_trading.Market_maker.create default_config in
  state.mid_price_cents <- 9500000;
  let fill_time = Time_ns.sub (Time_ns.now ()) (Time_ns.Span.of_sec 10.0) in
  let fr : Sibyl_trading.Market_maker.fill_record =
    { timestamp = fill_time
    ; side = Buy
    ; mid_at_fill_cents = 9500000
    ; evaluated = false
    }
  in
  state.recent_fills <- [ fr ];
  (* Price went UP after buy → not adverse *)
  state.mid_price_cents <- 9500000 + 5000;
  Sibyl_trading.Market_maker.evaluate_adverse state ~now:(Time_ns.now ());
  Alcotest.(check int) "adverse count = 0" 0 state.adverse_count;
  Alcotest.(check int) "total evaluated = 1" 1 state.total_evaluated

let test_spread_widens_on_high_adverse () =
  let state = Sibyl_trading.Market_maker.create default_config in
  state.adverse_count <- 4;
  state.total_evaluated <- 10;
  (* ratio = 0.40 > 0.30 → should use adverse_spread_mult *)
  let mult = Sibyl_trading.Market_maker.spread_multiplier state in
  Alcotest.(check (float 0.01)) "spread multiplier = 1.5" 1.5 mult

(* ══════════════════════════════════════════════════════════
   Group 6: snapshot_restore (3 tests)
   ══════════════════════════════════════════════════════════ *)

let test_snapshot_roundtrip () =
  let state = Sibyl_trading.Market_maker.create default_config in
  state.inventory <- 3;
  state.adverse_count <- 2;
  state.total_evaluated <- 7;
  state.mid_price_cents <- 9500000;
  state.paused <- true;
  let json = Sibyl_trading.Market_maker.snapshot state in
  (* Create fresh state and restore *)
  let state2 = Sibyl_trading.Market_maker.create default_config in
  Sibyl_trading.Market_maker.restore state2 json;
  Alcotest.(check int) "inventory restored" 3 state2.inventory;
  Alcotest.(check int) "adverse_count restored" 2 state2.adverse_count;
  Alcotest.(check int) "total_evaluated restored" 7 state2.total_evaluated;
  Alcotest.(check int) "mid_price_cents restored" 9500000 state2.mid_price_cents;
  Alcotest.(check bool) "paused restored" true state2.paused

let test_restore_empty_json () =
  let state = Sibyl_trading.Market_maker.create default_config in
  state.inventory <- 5;
  (* Restoring `Null should not crash and should leave fields unchanged *)
  Sibyl_trading.Market_maker.restore state `Null;
  Alcotest.(check int) "inventory unchanged after null restore" 5 state.inventory

let test_create_strategy_interface () =
  let strat = Sibyl_trading.Market_maker.create_strategy ~config:default_config () in
  Alcotest.(check string) "name" "market_maker" strat.name;
  let ob = make_ob ~bid:9499000 ~ask:9501000 () in
  let signals = strat.on_tick [ ob ] None in
  Alcotest.(check bool) "signals produced" true (List.length signals > 0)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run "market_maker"
    [ ( "reservation_price"
      , [ Alcotest.test_case "zero_inventory" `Quick test_reservation_at_zero_inventory
        ; Alcotest.test_case "long_shifts_down" `Quick test_reservation_long_shifts_down
        ; Alcotest.test_case "short_shifts_up" `Quick test_reservation_short_shifts_up
        ; Alcotest.test_case "symmetry" `Quick test_reservation_symmetry
        ; Alcotest.test_case "gamma_sensitivity" `Quick test_reservation_gamma_sensitivity
        ] )
    ; ( "optimal_spread"
      , [ Alcotest.test_case "positive" `Quick test_spread_positive
        ; Alcotest.test_case "wider_higher_gamma" `Quick test_spread_wider_with_higher_gamma
        ; Alcotest.test_case "wider_higher_sigma" `Quick test_spread_wider_with_higher_sigma
        ; Alcotest.test_case "floor" `Quick test_spread_floor
        ; Alcotest.test_case "narrows_near_horizon" `Quick test_spread_narrows_near_horizon
        ] )
    ; ( "signal_generation"
      , [ Alcotest.test_case "two_sided_quotes" `Quick test_two_sided_quotes
        ; Alcotest.test_case "bid_below_ask" `Quick test_bid_below_ask
        ; Alcotest.test_case "correct_instrument" `Quick test_signals_reference_correct_instrument
        ; Alcotest.test_case "reason_string" `Quick test_signals_reason_string
        ; Alcotest.test_case "quantity_one" `Quick test_quantity_is_one
        ; Alcotest.test_case "empty_ob" `Quick test_empty_orderbook_no_signals
        ; Alcotest.test_case "mid_updated" `Quick test_mid_price_updated
        ; Alcotest.test_case "paused" `Quick test_paused_no_signals
        ; Alcotest.test_case "wrong_instrument" `Quick test_wrong_instrument_no_signals
        ; Alcotest.test_case "symmetric_zero_inv" `Quick test_bid_ask_symmetric_at_zero_inventory
        ] )
    ; ( "inventory_management"
      , [ Alcotest.test_case "fill_updates" `Quick test_fill_updates_inventory
        ; Alcotest.test_case "sell_decrements" `Quick test_sell_fill_decrements
        ; Alcotest.test_case "clamped_at_max" `Quick test_inventory_clamped_at_max
        ; Alcotest.test_case "max_long_ask_only" `Quick test_at_max_long_only_ask
        ; Alcotest.test_case "max_short_bid_only" `Quick test_at_max_short_only_bid
        ; Alcotest.test_case "skew_shifts" `Quick test_skew_shifts_quotes
        ; Alcotest.test_case "zero_inv_no_skew" `Quick test_zero_inventory_no_skew
        ; Alcotest.test_case "multiple_fills" `Quick test_inventory_from_multiple_fills
        ] )
    ; ( "adverse_selection"
      , [ Alcotest.test_case "no_adverse_initially" `Quick test_no_adverse_initially
        ; Alcotest.test_case "adverse_detected" `Quick test_adverse_detected
        ; Alcotest.test_case "non_adverse" `Quick test_non_adverse_fill
        ; Alcotest.test_case "spread_widens" `Quick test_spread_widens_on_high_adverse
        ] )
    ; ( "snapshot_restore"
      , [ Alcotest.test_case "roundtrip" `Quick test_snapshot_roundtrip
        ; Alcotest.test_case "null_json" `Quick test_restore_empty_json
        ; Alcotest.test_case "strategy_interface" `Quick test_create_strategy_interface
        ] )
    ]
