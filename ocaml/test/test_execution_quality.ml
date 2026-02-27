(** Tests for execution quality: slippage tracker and Greeks validator. *)

open! Core
open Sibyl_contract.Instrument

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

(** Helper: create a trading signal. *)
let make_signal ~price_cents ~quantity ~side =
  Sibyl_trading.Strategy_intf.
    { instrument = btc_perp; side; price_cents; quantity; reason = "test" }

(** Helper: create a fill. *)
let make_fill ~price_cents ~quantity ~side =
  { order_id = "test-001"; instrument = btc_perp; side; price_cents
  ; quantity; timestamp = Time_ns.now (); fee_cents = 0 }

(* ══════════════════════════════════════════════════════════
   Group 1: Slippage tracker (10 tests)
   ══════════════════════════════════════════════════════════ *)

let test_create_defaults () =
  let sl = Sibyl_trading.Slippage.create () in
  Alcotest.(check int) "default window = 200" 200 sl.window;
  Alcotest.(check int) "initial count = 0" 0 (Sibyl_trading.Slippage.count sl)

let test_record_buy_slippage () =
  let sl = Sibyl_trading.Slippage.create () in
  let signal = make_signal ~price_cents:100 ~quantity:1 ~side:Buy in
  let fill = make_fill ~price_cents:102 ~quantity:1 ~side:Buy in
  Sibyl_trading.Slippage.record sl ~signal ~fill;
  (* BUY: slippage_cents = actual - expected = 102 - 100 = 2 (positive, overpaid) *)
  Alcotest.(check int) "total_slippage_cents = 2" 2 sl.total_slippage_cents

let test_record_sell_slippage () =
  let sl = Sibyl_trading.Slippage.create () in
  let signal = make_signal ~price_cents:100 ~quantity:1 ~side:Sell in
  let fill = make_fill ~price_cents:98 ~quantity:1 ~side:Sell in
  Sibyl_trading.Slippage.record sl ~signal ~fill;
  (* SELL: slippage_cents = expected - actual = 100 - 98 = 2 (positive, undersold) *)
  Alcotest.(check int) "total_slippage_cents = 2" 2 sl.total_slippage_cents

let test_record_zero_slippage () =
  let sl = Sibyl_trading.Slippage.create () in
  let signal = make_signal ~price_cents:100 ~quantity:1 ~side:Buy in
  let fill = make_fill ~price_cents:100 ~quantity:1 ~side:Buy in
  Sibyl_trading.Slippage.record sl ~signal ~fill;
  Alcotest.(check int) "total_slippage_cents = 0" 0 sl.total_slippage_cents;
  let mean = Sibyl_trading.Slippage.mean_slippage_bps sl in
  Alcotest.(check (float 0.001)) "mean bps = 0" 0.0 mean

let test_mean_slippage_bps () =
  let sl = Sibyl_trading.Slippage.create () in
  (* Record 3 fills: slippage_bps = |slip_cents| / expected * 10000 *)
  (* Fill 1: BUY at 1000, fill at 1010 → slip=10, bps = 10/1000 * 10000 = 100 *)
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1010 ~quantity:1 ~side:Buy);
  (* Fill 2: BUY at 1000, fill at 1020 → slip=20, bps = 20/1000 * 10000 = 200 *)
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1020 ~quantity:1 ~side:Buy);
  (* Fill 3: BUY at 1000, fill at 1030 → slip=30, bps = 30/1000 * 10000 = 300 *)
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1030 ~quantity:1 ~side:Buy);
  let mean = Sibyl_trading.Slippage.mean_slippage_bps sl in
  (* Mean = (100 + 200 + 300) / 3 = 200 *)
  Alcotest.(check (float 0.01)) "mean bps = 200" 200.0 mean

let test_worst_slippage_bps () =
  let sl = Sibyl_trading.Slippage.create () in
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1010 ~quantity:1 ~side:Buy);
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1030 ~quantity:1 ~side:Buy);
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1020 ~quantity:1 ~side:Buy);
  let worst = Sibyl_trading.Slippage.worst_slippage_bps sl in
  (* Worst = 300 bps (the 1030 fill) *)
  Alcotest.(check (float 0.01)) "worst bps = 300" 300.0 worst

let test_mean_by_side_buy () =
  let sl = Sibyl_trading.Slippage.create () in
  (* BUY: 1000 → 1010, bps = 100 *)
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1010 ~quantity:1 ~side:Buy);
  (* SELL: 1000 → 990, bps = 100 *)
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Sell)
    ~fill:(make_fill ~price_cents:990 ~quantity:1 ~side:Sell);
  (* BUY: 1000 → 1020, bps = 200 *)
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1020 ~quantity:1 ~side:Buy);
  let buy_mean = Sibyl_trading.Slippage.mean_by_side sl Buy in
  (* Buy mean = (100 + 200) / 2 = 150 *)
  Alcotest.(check (float 0.01)) "buy mean bps = 150" 150.0 buy_mean

let test_mean_by_side_sell () =
  let sl = Sibyl_trading.Slippage.create () in
  (* BUY: 1000 → 1010, bps = 100 *)
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1010 ~quantity:1 ~side:Buy);
  (* SELL: 1000 → 980, bps = 200 *)
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Sell)
    ~fill:(make_fill ~price_cents:980 ~quantity:1 ~side:Sell);
  (* SELL: 1000 → 990, bps = 100 *)
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Sell)
    ~fill:(make_fill ~price_cents:990 ~quantity:1 ~side:Sell);
  let sell_mean = Sibyl_trading.Slippage.mean_by_side sl Sell in
  (* Sell mean = (200 + 100) / 2 = 150 *)
  Alcotest.(check (float 0.01)) "sell mean bps = 150" 150.0 sell_mean

let test_window_eviction () =
  let sl = Sibyl_trading.Slippage.create ~window:2 () in
  (* Record 3 fills — oldest should be evicted *)
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1010 ~quantity:1 ~side:Buy);
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1020 ~quantity:1 ~side:Buy);
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1030 ~quantity:1 ~side:Buy);
  Alcotest.(check int) "count stays at 2" 2 (Sibyl_trading.Slippage.count sl);
  (* total_records should be 3 (cumulative), but window only keeps 2 *)
  Alcotest.(check int) "total_records = 3" 3 sl.total_records

let test_snapshot_json () =
  let sl = Sibyl_trading.Slippage.create () in
  Sibyl_trading.Slippage.record sl
    ~signal:(make_signal ~price_cents:1000 ~quantity:1 ~side:Buy)
    ~fill:(make_fill ~price_cents:1010 ~quantity:1 ~side:Buy);
  let json = Sibyl_trading.Slippage.snapshot sl in
  match json with
  | `Assoc fields ->
    let has key = List.exists fields ~f:(fun (k, _) -> String.equal k key) in
    Alcotest.(check bool) "has mean_bps" true (has "mean_bps");
    Alcotest.(check bool) "has worst_bps" true (has "worst_bps");
    Alcotest.(check bool) "has count" true (has "count");
    Alcotest.(check bool) "has total_slippage_cents" true (has "total_slippage_cents");
    Alcotest.(check bool) "has buy_mean_bps" true (has "buy_mean_bps");
    Alcotest.(check bool) "has sell_mean_bps" true (has "sell_mean_bps")
  | _ ->
    Alcotest.fail "snapshot should be Assoc"

(* ══════════════════════════════════════════════════════════
   Group 2: Greeks validator (10 tests)
   ══════════════════════════════════════════════════════════ *)

let test_default_bounds () =
  let b = Sibyl_risk.Greeks_validator.default_bounds in
  Alcotest.(check (float 0.001)) "max_abs_delta_per_unit" 1.5 b.max_abs_delta_per_unit;
  Alcotest.(check (float 0.001)) "max_abs_gamma_per_unit" 0.10 b.max_abs_gamma_per_unit;
  Alcotest.(check (float 0.001)) "max_abs_vega_per_unit" 100.0 b.max_abs_vega_per_unit;
  Alcotest.(check (float 0.001)) "max_abs_theta_per_unit" 50.0 b.max_abs_theta_per_unit;
  Alcotest.(check (float 0.001)) "min_spot" 0.01 b.min_spot;
  Alcotest.(check (float 0.001)) "max_vol" 5.0 b.max_vol;
  Alcotest.(check (float 0.0001)) "min_tte_years" 0.001 b.min_tte_years

let test_valid_inputs_pass () =
  let b = Sibyl_risk.Greeks_validator.default_bounds in
  let violations =
    Sibyl_risk.Greeks_validator.validate_inputs b
      ~spot:100.0 ~vol:0.3 ~tte:0.5 ~instrument:"BTC-PERP"
  in
  Alcotest.(check int) "no violations" 0 (List.length violations)

let test_zero_spot_violation () =
  let b = Sibyl_risk.Greeks_validator.default_bounds in
  let violations =
    Sibyl_risk.Greeks_validator.validate_inputs b
      ~spot:0.0 ~vol:0.3 ~tte:0.5 ~instrument:"BTC-PERP"
  in
  Alcotest.(check int) "1 violation" 1 (List.length violations);
  let v = List.hd_exn violations in
  Alcotest.(check string) "field = spot" "spot" v.field

let test_negative_spot_violation () =
  let b = Sibyl_risk.Greeks_validator.default_bounds in
  let violations =
    Sibyl_risk.Greeks_validator.validate_inputs b
      ~spot:(-1.0) ~vol:0.3 ~tte:0.5 ~instrument:"BTC-PERP"
  in
  Alcotest.(check int) "1 violation" 1 (List.length violations);
  let v = List.hd_exn violations in
  Alcotest.(check string) "field = spot" "spot" v.field

let test_excessive_vol_violation () =
  let b = Sibyl_risk.Greeks_validator.default_bounds in
  let violations =
    Sibyl_risk.Greeks_validator.validate_inputs b
      ~spot:100.0 ~vol:10.0 ~tte:0.5 ~instrument:"BTC-PERP"
  in
  Alcotest.(check int) "1 violation" 1 (List.length violations);
  let v = List.hd_exn violations in
  Alcotest.(check string) "field = vol" "vol" v.field

let test_tiny_tte_violation () =
  let b = Sibyl_risk.Greeks_validator.default_bounds in
  let violations =
    Sibyl_risk.Greeks_validator.validate_inputs b
      ~spot:100.0 ~vol:0.3 ~tte:0.0001 ~instrument:"BTC-PERP"
  in
  Alcotest.(check int) "1 violation" 1 (List.length violations);
  let v = List.hd_exn violations in
  Alcotest.(check string) "field = tte" "tte" v.field

let test_valid_greeks_pass () =
  let b = Sibyl_risk.Greeks_validator.default_bounds in
  let greeks =
    Sibyl_contract.Greeks.{ delta = 0.5; gamma = 0.01; vega = 10.0; theta = -5.0; rho = 0.0 }
  in
  let violations =
    Sibyl_risk.Greeks_validator.validate_greeks b
      ~greeks ~quantity:1 ~instrument:"BTC-PERP"
  in
  Alcotest.(check int) "no violations" 0 (List.length violations)

let test_excessive_delta_violation () =
  let b = Sibyl_risk.Greeks_validator.default_bounds in
  let greeks =
    Sibyl_contract.Greeks.{ delta = 2.0; gamma = 0.01; vega = 10.0; theta = -5.0; rho = 0.0 }
  in
  let violations =
    Sibyl_risk.Greeks_validator.validate_greeks b
      ~greeks ~quantity:1 ~instrument:"BTC-PERP"
  in
  (* |2.0 / 1| = 2.0 > 1.5 → delta violation *)
  Alcotest.(check bool) "has violations" true (List.length violations > 0);
  let has_delta =
    List.exists violations ~f:(fun v -> String.equal v.field "delta")
  in
  Alcotest.(check bool) "delta violation" true has_delta

let test_clamp_greeks () =
  let b = Sibyl_risk.Greeks_validator.default_bounds in
  let greeks =
    Sibyl_contract.Greeks.{ delta = 2.0; gamma = 0.01; vega = 10.0; theta = -5.0; rho = 0.1 }
  in
  let clamped = Sibyl_risk.Greeks_validator.clamp_greeks b ~greeks ~quantity:1 in
  (* delta should be clamped to 1.5 (max_abs_delta_per_unit * abs_qty = 1.5 * 1) *)
  Alcotest.(check (float 0.001)) "delta clamped to 1.5" 1.5 clamped.delta;
  (* gamma, vega, theta are within bounds — unchanged *)
  Alcotest.(check (float 0.001)) "gamma unchanged" 0.01 clamped.gamma;
  Alcotest.(check (float 0.001)) "vega unchanged" 10.0 clamped.vega;
  Alcotest.(check (float 0.001)) "theta unchanged" (-5.0) clamped.theta;
  (* rho is not clamped *)
  Alcotest.(check (float 0.001)) "rho unchanged" 0.1 clamped.rho

let test_validated_greeks_clamp () =
  let b = Sibyl_risk.Greeks_validator.default_bounds in
  let greeks =
    Sibyl_contract.Greeks.{ delta = 2.0; gamma = 0.01; vega = 10.0; theta = -5.0; rho = 0.0 }
  in
  let clamped_greeks, violations =
    Sibyl_risk.Greeks_validator.validated_greeks b
      ~greeks ~quantity:1 ~instrument:"BTC-PERP" ~clamp:true
  in
  (* Should have violations reported *)
  Alcotest.(check bool) "has violations" true (List.length violations > 0);
  (* But greeks should be clamped *)
  Alcotest.(check (float 0.001)) "delta clamped to 1.5" 1.5 clamped_greeks.delta;
  (* Other greeks within bounds — unchanged *)
  Alcotest.(check (float 0.001)) "gamma unchanged" 0.01 clamped_greeks.gamma

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run "Execution Quality"
    [ ( "slippage"
      , [ Alcotest.test_case "create_defaults" `Quick test_create_defaults
        ; Alcotest.test_case "buy_slippage" `Quick test_record_buy_slippage
        ; Alcotest.test_case "sell_slippage" `Quick test_record_sell_slippage
        ; Alcotest.test_case "zero_slippage" `Quick test_record_zero_slippage
        ; Alcotest.test_case "mean_slippage_bps" `Quick test_mean_slippage_bps
        ; Alcotest.test_case "worst_slippage_bps" `Quick test_worst_slippage_bps
        ; Alcotest.test_case "mean_by_side_buy" `Quick test_mean_by_side_buy
        ; Alcotest.test_case "mean_by_side_sell" `Quick test_mean_by_side_sell
        ; Alcotest.test_case "window_eviction" `Quick test_window_eviction
        ; Alcotest.test_case "snapshot_json" `Quick test_snapshot_json
        ] )
    ; ( "greeks_validator"
      , [ Alcotest.test_case "default_bounds" `Quick test_default_bounds
        ; Alcotest.test_case "valid_inputs_pass" `Quick test_valid_inputs_pass
        ; Alcotest.test_case "zero_spot_violation" `Quick test_zero_spot_violation
        ; Alcotest.test_case "negative_spot_violation" `Quick test_negative_spot_violation
        ; Alcotest.test_case "excessive_vol_violation" `Quick test_excessive_vol_violation
        ; Alcotest.test_case "tiny_tte_violation" `Quick test_tiny_tte_violation
        ; Alcotest.test_case "valid_greeks_pass" `Quick test_valid_greeks_pass
        ; Alcotest.test_case "excessive_delta_violation" `Quick test_excessive_delta_violation
        ; Alcotest.test_case "clamp_greeks" `Quick test_clamp_greeks
        ; Alcotest.test_case "validated_greeks_clamp" `Quick test_validated_greeks_clamp
        ] )
    ]
