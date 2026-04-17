open! Core
open Sibyl_contract.Instrument
open Sibyl_risk

let ob ~bid_p ~bid_q ~ask_p ~ask_q =
  { instrument = Future { underlying = "BTC"; expiry = Perpetual
                        ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }
  ; bids = [ { price_cents = bid_p; quantity = bid_q } ]
  ; asks = [ { price_cents = ask_p; quantity = ask_q } ]
  ; timestamp = Time_ns.now ()
  }

let empty_ob =
  { instrument = Future { underlying = "BTC"; expiry = Perpetual
                        ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }
  ; bids = []; asks = []
  ; timestamp = Time_ns.now ()
  }

let cfg = Liquidity_gate.default_config

let test_normal_passes () =
  (* 100 spread / 10000 mid = 1% spread, 50 depth *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9950 ~bid_q:50 ~ask_p:10050 ~ask_q:50) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale 1.0" 1.0 r.scale;
  Alcotest.(check string) "reason" "liquid" r.reason

let test_wide_spread_blocks () =
  (* 2000 spread / 10000 mid = 20% > 15% max *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9000 ~bid_q:50 ~ask_p:11000 ~ask_q:50) in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check string) "reason" "spread_too_wide" r.reason

let test_thin_depth_blocks () =
  (* Good spread but only 5 lots < 10 min *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9990 ~bid_q:5 ~ask_p:10010 ~ask_q:5) in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check string) "reason" "thin_book" r.reason

let test_at_threshold_passes () =
  (* Exactly at max_spread_pct boundary (15% = 1500/10000) *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9250 ~bid_q:50 ~ask_p:10750 ~ask_q:50) in
  Alcotest.(check bool) "approved" true r.approved

let test_just_above_threshold_blocks () =
  (* Just over 15%: 1600/10000 = 16% *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9200 ~bid_q:50 ~ask_p:10800 ~ask_q:50) in
  Alcotest.(check bool) "blocked" false r.approved

let test_soft_scaling () =
  (* 10% spread = in 8%-15% soft zone *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9500 ~bid_q:50 ~ask_p:10500 ~ask_q:50) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check string) "reason" "moderate_spread" r.reason;
  Alcotest.(check bool) "scaled down" true Float.(r.scale < 1.0);
  Alcotest.(check bool) "above min" true Float.(r.scale >= 0.5)

let test_scale_floor () =
  (* 14.9% spread — almost at max, scale should be near min_scale *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9255 ~bid_q:50 ~ask_p:10745 ~ask_q:50) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check bool) "near floor" true Float.(r.scale >= 0.5)

let test_empty_bids_passes () =
  (* Post-audit: empty bids BLOCK (was fail-open with "no_quotes") *)
  let ob = { empty_ob with asks = [{ price_cents = 10000; quantity = 50 }] } in
  let r = Liquidity_gate.check cfg ob in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check string) "reason" "empty_book" r.reason

let test_empty_asks_passes () =
  (* Post-audit: empty asks BLOCK *)
  let ob = { empty_ob with bids = [{ price_cents = 10000; quantity = 50 }] } in
  let r = Liquidity_gate.check cfg ob in
  Alcotest.(check bool) "blocked" false r.approved

let test_zero_mid_blocks () =
  let r = Liquidity_gate.check cfg (ob ~bid_p:0 ~bid_q:50 ~ask_p:0 ~ask_q:50) in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check string) "reason" "zero_mid_price" r.reason

let test_single_level_depth () =
  let r = Liquidity_gate.check cfg (ob ~bid_p:9990 ~bid_q:100 ~ask_p:10010 ~ask_q:8) in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check string) "reason" "thin_book" r.reason

let test_deep_book_passes () =
  let r = Liquidity_gate.check cfg (ob ~bid_p:9990 ~bid_q:500 ~ask_p:10010 ~ask_q:500) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check string) "reason" "liquid" r.reason

let test_enforce_off () =
  let cfg = { cfg with enforce = false } in
  let r = Liquidity_gate.check cfg (ob ~bid_p:1 ~bid_q:1 ~ask_p:99999 ~ask_q:1) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check string) "reason" "enforce_off" r.reason

let test_spread_reason_wins () =
  (* Both spread and depth bad — spread checked first *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9000 ~bid_q:3 ~ask_p:11000 ~ask_q:3) in
  Alcotest.(check string) "reason" "spread_too_wide" r.reason

let test_custom_config () =
  let cfg : Liquidity_gate.config =
    { max_spread_pct = 0.05; min_depth_contracts = 100
    ; scale_threshold_pct = 0.02; min_scale = 0.3; enforce = true } in
  (* 2% spread on custom with 2% scale threshold — at boundary *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9900 ~bid_q:200 ~ask_p:10100 ~ask_q:200) in
  Alcotest.(check bool) "approved" true r.approved

let () =
  Alcotest.run "liquidity_gate"
    [ "liquidity_gate",
      [ Alcotest.test_case "normal_passes" `Quick test_normal_passes
      ; Alcotest.test_case "wide_spread_blocks" `Quick test_wide_spread_blocks
      ; Alcotest.test_case "thin_depth_blocks" `Quick test_thin_depth_blocks
      ; Alcotest.test_case "at_threshold_passes" `Quick test_at_threshold_passes
      ; Alcotest.test_case "just_above_threshold_blocks" `Quick test_just_above_threshold_blocks
      ; Alcotest.test_case "soft_scaling" `Quick test_soft_scaling
      ; Alcotest.test_case "scale_floor" `Quick test_scale_floor
      ; Alcotest.test_case "empty_bids_passes" `Quick test_empty_bids_passes
      ; Alcotest.test_case "empty_asks_passes" `Quick test_empty_asks_passes
      ; Alcotest.test_case "zero_mid_blocks" `Quick test_zero_mid_blocks
      ; Alcotest.test_case "single_level_depth" `Quick test_single_level_depth
      ; Alcotest.test_case "deep_book_passes" `Quick test_deep_book_passes
      ; Alcotest.test_case "enforce_off" `Quick test_enforce_off
      ; Alcotest.test_case "spread_reason_wins" `Quick test_spread_reason_wins
      ; Alcotest.test_case "custom_config" `Quick test_custom_config
      ]
    ]
