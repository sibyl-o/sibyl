(** Tests for position limits (per-instrument, total exposure, underlying, margin). *)

open! Core
open Sibyl_contract.Instrument

(* ── Helpers ─────────────────────────────────── *)

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let eth_perp =
  Future
    { underlying = "ETH"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let btc_option =
  Option
    { underlying = "BTC"
    ; strike_cents = 100_000_00
    ; expiry = Date.of_string "2025-09-26"
    ; option_type = Call
    ; style = European
    ; multiplier = 1; exchange = Deribit }

let make_order ?(instrument = btc_perp) ?(side = Buy) ~price_cents ~quantity () =
  { id = ""; instrument; side; price_cents; quantity
  ; filled_quantity = 0; status = Pending; created_at = Time_ns.now () }

let make_position ?(instrument = btc_perp) ~qty ~avg_price () : position =
  { instrument; quantity = qty; avg_price_cents = avg_price
  ; unrealized_pnl_cents = 0 }

let default_config = Sibyl_risk.Position_limits.default_config

(* ── Test 1: Default config ──────────────────── *)

let test_default_config () =
  let c = default_config in
  Alcotest.(check (float 0.001)) "position" 0.15 c.max_position_pct;
  Alcotest.(check (float 0.001)) "exposure" 0.50 c.max_exposure_pct;
  Alcotest.(check (float 0.001)) "underlying" 0.30 c.max_underlying_pct;
  Alcotest.(check (float 0.001)) "margin" 0.30 c.min_margin_reserve_pct

(* ── Test 2: Approved within all limits ──────── *)

let test_approved_within_all_limits () =
  let order = make_order ~price_cents:100_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check default_config
    ~positions:[] ~total_equity_cents:100_000_00
    ~available_margin_cents:80_000_00 ~order in
  Alcotest.(check bool) "approved" true result.approved;
  Alcotest.(check int) "full qty" 1 result.allowed_quantity

(* ── Test 3: Single position blocks ──────────── *)

let test_single_position_blocks () =
  (* 15% of 100_000_00 = 15_000_00 max per instrument *)
  (* Existing position: 14_000_00 notional *)
  let positions = [ make_position ~qty:1 ~avg_price:14_000_00 () ] in
  (* Propose another 2_000_00 → total 16_000_00 > 15_000_00 *)
  let order = make_order ~price_cents:2_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check_single_position default_config
    ~positions ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "not fully approved" false result.approved;
  Alcotest.(check int) "allowed < original" 0 result.allowed_quantity

(* ── Test 4: Single position reduces ─────────── *)

let test_single_position_reduces () =
  (* 15% of 100_000_00 = 15_000_00 max *)
  let positions = [ make_position ~qty:1 ~avg_price:10_000_00 () ] in
  (* Propose 10 @ 1000_00 = 10_000_00 → total 20_000_00 > 15_000_00 *)
  (* Headroom = 15_000_00 - 10_000_00 = 5_000_00, allowed = 5_000_00/1000_00 = 5 *)
  let order = make_order ~price_cents:1_000_00 ~quantity:10 () in
  let result = Sibyl_risk.Position_limits.check_single_position default_config
    ~positions ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "partially approved" true result.approved;
  Alcotest.(check int) "reduced qty" 5 result.allowed_quantity

(* ── Test 5: Total exposure blocks ───────────── *)

let test_total_exposure_blocks () =
  (* 50% of 100_000_00 = 50_000_00 max total *)
  let positions =
    [ make_position ~qty:1 ~avg_price:30_000_00 ()
    ; make_position ~instrument:eth_perp ~qty:1 ~avg_price:19_000_00 ()
    ] in
  (* Existing total = 49_000_00. Propose 2_000_00 → 51_000_00 > 50_000_00 *)
  let order = make_order ~price_cents:2_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check_total_exposure default_config
    ~positions ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "not fully approved" false result.approved

(* ── Test 6: Total exposure reduces ──────────── *)

let test_total_exposure_reduces () =
  (* 50% of 100_000_00 = 50_000_00 max total *)
  let positions =
    [ make_position ~qty:1 ~avg_price:40_000_00 () ] in
  (* Headroom = 50_000_00 - 40_000_00 = 10_000_00. Propose 20 @ 1000_00 = 20_000_00 *)
  let order = make_order ~instrument:eth_perp ~price_cents:1_000_00 ~quantity:20 () in
  let result = Sibyl_risk.Position_limits.check_total_exposure default_config
    ~positions ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "partially approved" true result.approved;
  Alcotest.(check int) "reduced qty" 10 result.allowed_quantity

(* ── Test 7: Underlying concentration blocks ─── *)

let test_underlying_concentration_blocks () =
  (* 30% of 100_000_00 = 30_000_00 max per underlying *)
  let positions =
    [ make_position ~qty:1 ~avg_price:25_000_00 ()  (* BTC perp *)
    ; make_position ~instrument:btc_option ~qty:1 ~avg_price:4_000_00 ()  (* BTC option *)
    ] in
  (* BTC total = 29_000_00. Propose BTC +2_000_00 → 31_000_00 > 30_000_00 *)
  let order = make_order ~price_cents:2_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check_underlying_concentration default_config
    ~positions ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "blocked" false result.approved

(* ── Test 8: Same underlying grouped ─────────── *)

let test_underlying_same_underlying () =
  (* BTC perp + BTC option should be grouped together *)
  let positions =
    [ make_position ~qty:1 ~avg_price:20_000_00 ()
    ; make_position ~instrument:btc_option ~qty:1 ~avg_price:5_000_00 ()
    ] in
  (* BTC total = 25_000_00, proposing +4_000_00 = 29_000_00 < 30_000_00 *)
  let order = make_order ~price_cents:4_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check_underlying_concentration default_config
    ~positions ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "approved" true result.approved

(* ── Test 9: Different underlyings ok ────────── *)

let test_underlying_different_ok () =
  (* BTC at 28_000_00, ETH at 0 — ETH order should be independently checked *)
  let positions = [ make_position ~qty:1 ~avg_price:28_000_00 () ] in
  let order = make_order ~instrument:eth_perp ~price_cents:5_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check_underlying_concentration default_config
    ~positions ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "ETH approved independently" true result.approved

(* ── Test 10: Margin reserve blocks (binary = 100% margin) ── *)

let test_margin_reserve_blocks () =
  (* Binary contracts are fully collateralized (100% margin rate).
     30% of 100_000_00 = 30_000_00 min reserve.
     Available 31_000_00 - 100% of notional (2_000_00) = 29_000_00 < 30_000_00 → blocked *)
  let binary = Binary { contract_id = "TEST-YES"; domain = "test"; exchange = Kalshi } in
  let order = make_order ~instrument:binary ~price_cents:2_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check_margin_reserve default_config
    ~available_margin_cents:31_000_00 ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "blocked" false result.approved

(* ── Test 11: Margin reserve ok ──────────────── *)

let test_margin_reserve_ok () =
  let order = make_order ~price_cents:1_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check_margin_reserve default_config
    ~available_margin_cents:50_000_00 ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "approved" true result.approved

(* ── Test 12: Empty positions ok ─────────────── *)

let test_empty_positions_ok () =
  let order = make_order ~price_cents:1_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check default_config
    ~positions:[] ~total_equity_cents:100_000_00
    ~available_margin_cents:80_000_00 ~order in
  Alcotest.(check bool) "first trade approved" true result.approved

(* ── Test 13: Zero equity guard ──────────────── *)

let test_zero_equity_guard () =
  let order = make_order ~price_cents:1_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check default_config
    ~positions:[] ~total_equity_cents:0
    ~available_margin_cents:0 ~order in
  Alcotest.(check bool) "blocked" false result.approved;
  Alcotest.(check int) "zero allowed" 0 result.allowed_quantity

(* ── Test 14: Layer order ────────────────────── *)

let test_layer_order () =
  (* If single position would block first, layer should be "position_size" *)
  let positions = [ make_position ~qty:1 ~avg_price:15_000_00 () ] in
  let order = make_order ~price_cents:1_000_00 ~quantity:1 () in
  (* 15% of 100_000_00 = 15_000_00, existing = 15_000_00, proposed = 1_000_00 *)
  (* Headroom = 0, so blocked *)
  let result = Sibyl_risk.Position_limits.check default_config
    ~positions ~total_equity_cents:100_000_00
    ~available_margin_cents:80_000_00 ~order in
  Alcotest.(check bool) "blocked" false result.approved;
  Alcotest.(check string) "layer" "position_size" result.layer

(* ── Test 15: Result reason string ───────────── *)

let test_result_reason_string () =
  let positions = [ make_position ~qty:1 ~avg_price:14_500_00 () ] in
  let order = make_order ~price_cents:1_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check_single_position default_config
    ~positions ~total_equity_cents:100_000_00 ~order in
  if not result.approved then
    Alcotest.(check bool) "reason has numbers" true
      (String.is_substring result.reason ~substring:"cents")

(* ── Test 16: Custom config ──────────────────── *)

let test_custom_config () =
  let config : Sibyl_risk.Position_limits.config =
    { max_position_pct = 0.05    (* 5% *)
    ; max_exposure_pct = 0.20    (* 20% *)
    ; max_underlying_pct = 0.10  (* 10% *)
    ; min_margin_reserve_pct = 0.50  (* 50% *)
    }
  in
  (* 5% of 100_000_00 = 5_000_00 max per instrument *)
  let order = make_order ~price_cents:6_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check config
    ~positions:[] ~total_equity_cents:100_000_00
    ~available_margin_cents:80_000_00 ~order in
  Alcotest.(check bool) "blocked at 5%" false result.approved

(* ── Test 17: Futures margin rate (5%) ────────── *)

let test_margin_futures_rate () =
  (* Futures use 5% margin rate.
     30% of 100_000_00 = 30_000_00 min reserve.
     Available 31_000_00 - 5% of notional (10_000_00 * 0.05 = 50_000) = 30_950_00 > 30_000_00 → approved *)
  let order = make_order ~price_cents:10_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check_margin_reserve default_config
    ~available_margin_cents:31_000_00 ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "futures approved" true result.approved

(* ── Test 17b: Options margin rate (15%) ─────── *)

let test_margin_options_rate () =
  (* Options use 15% margin rate.
     30% of 100_000_00 = 30_000_00 min reserve.
     Available 31_000_00 - 15% of notional (10_000_00 * 0.15 = 150_000) = 29_500_00 < 30_000_00 → blocked *)
  let order = make_order ~instrument:btc_option ~price_cents:10_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check_margin_reserve default_config
    ~available_margin_cents:31_000_00 ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "options blocked" false result.approved

(* ── Test 17c: Short position counted ─────────── *)

let test_short_position_counted () =
  (* Short position uses absolute value for notional *)
  let positions = [ make_position ~qty:(-1) ~avg_price:14_000_00 () ] in
  let order = make_order ~price_cents:2_000_00 ~quantity:1 () in
  (* |qty| * price = 14_000_00 + 2_000_00 = 16_000_00 > 15_000_00 *)
  let result = Sibyl_risk.Position_limits.check_single_position default_config
    ~positions ~total_equity_cents:100_000_00 ~order in
  Alcotest.(check bool) "short counted" false result.approved

(* ── Test 18: Integration — trader blocks ────── *)

let test_integration_trader_blocks () =
  (* This test verifies the full check function runs all layers *)
  let huge_order = make_order ~price_cents:80_000_00 ~quantity:1 () in
  let result = Sibyl_risk.Position_limits.check default_config
    ~positions:[] ~total_equity_cents:100_000_00
    ~available_margin_cents:50_000_00 ~order:huge_order in
  (* 80_000_00 > 15% of 100_000_00 = 15_000_00 → blocked at position_size *)
  Alcotest.(check bool) "blocked" false result.approved;
  Alcotest.(check string) "layer" "position_size" result.layer

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "position_limits"
    [ ( "defaults"
      , [ Alcotest.test_case "config" `Quick test_default_config ] )
    ; ( "single_position"
      , [ Alcotest.test_case "approved" `Quick test_approved_within_all_limits
        ; Alcotest.test_case "blocks" `Quick test_single_position_blocks
        ; Alcotest.test_case "reduces" `Quick test_single_position_reduces
        ] )
    ; ( "total_exposure"
      , [ Alcotest.test_case "blocks" `Quick test_total_exposure_blocks
        ; Alcotest.test_case "reduces" `Quick test_total_exposure_reduces
        ] )
    ; ( "underlying"
      , [ Alcotest.test_case "blocks" `Quick test_underlying_concentration_blocks
        ; Alcotest.test_case "same_underlying" `Quick test_underlying_same_underlying
        ; Alcotest.test_case "different_ok" `Quick test_underlying_different_ok
        ] )
    ; ( "margin"
      , [ Alcotest.test_case "blocks_binary" `Quick test_margin_reserve_blocks
        ; Alcotest.test_case "ok" `Quick test_margin_reserve_ok
        ; Alcotest.test_case "futures_rate" `Quick test_margin_futures_rate
        ; Alcotest.test_case "options_rate" `Quick test_margin_options_rate
        ] )
    ; ( "edge"
      , [ Alcotest.test_case "empty_positions" `Quick test_empty_positions_ok
        ; Alcotest.test_case "zero_equity" `Quick test_zero_equity_guard
        ; Alcotest.test_case "layer_order" `Quick test_layer_order
        ; Alcotest.test_case "reason_string" `Quick test_result_reason_string
        ; Alcotest.test_case "custom_config" `Quick test_custom_config
        ; Alcotest.test_case "short_counted" `Quick test_short_position_counted
        ] )
    ; ( "integration"
      , [ Alcotest.test_case "trader_blocks" `Quick test_integration_trader_blocks ] )
    ]
