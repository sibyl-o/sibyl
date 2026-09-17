(** Tests for covered call strike selection. *)

open! Core

let default_params =
  Sibyl_trading.Covered_call.{
    spot = 100.0; sigma = 0.30; rate = 0.05; tau = 0.25; otm_factor = 0.50
  }

(* ── Optimal strike is OTM ──────────────── *)

let test_optimal_strike_otm () =
  let strike = Sibyl_trading.Covered_call.optimal_strike default_params in
  Alcotest.(check bool) "strike > spot" true Float.(strike > default_params.spot)

(* ── Higher vol → higher strike ────────── *)

let test_higher_vol_higher_strike () =
  let low_vol = { default_params with sigma = 0.20 } in
  let high_vol = { default_params with sigma = 0.50 } in
  let s1 = Sibyl_trading.Covered_call.optimal_strike low_vol in
  let s2 = Sibyl_trading.Covered_call.optimal_strike high_vol in
  Alcotest.(check bool) "higher vol → higher strike" true Float.(s2 > s1)

(* ── Premium is positive ────────────────── *)

let test_premium_positive () =
  let premium = Sibyl_trading.Covered_call.expected_premium default_params in
  Alcotest.(check bool) "premium > 0" true Float.(premium > 0.0)

(* ── Breakeven below spot ────────────────── *)

let test_breakeven_below_spot () =
  let be = Sibyl_trading.Covered_call.breakeven default_params in
  Alcotest.(check bool) "breakeven < spot" true Float.(be < default_params.spot)

(* ── otm_factor=0 → ATM strike ──────────── *)

let test_atm_strike () =
  let p = { default_params with otm_factor = 0.0 } in
  let strike = Sibyl_trading.Covered_call.optimal_strike p in
  Alcotest.(check (float 0.001)) "ATM strike = spot" default_params.spot strike

(* ── Max profit positive ──────────────── *)

let test_max_profit_positive () =
  let mp = Sibyl_trading.Covered_call.max_profit default_params in
  Alcotest.(check bool) "max profit > 0" true Float.(mp > 0.0)

(* ── Longer tau → higher strike ────────── *)

let test_longer_tau_higher_strike () =
  let short = { default_params with tau = 0.10 } in
  let long = { default_params with tau = 1.0 } in
  let s1 = Sibyl_trading.Covered_call.optimal_strike short in
  let s2 = Sibyl_trading.Covered_call.optimal_strike long in
  Alcotest.(check bool) "longer tau → higher strike" true Float.(s2 > s1)

(* ── Earnings block (ADR-018 P1) ────────── *)

(* A candidate that clears every existing gate (high IV rank, low conviction,
   100 shares, valid spot/vol) so the only variable under test is the new
   across-earnings suppression. *)
let passing_candidate =
  Sibyl_trading.Covered_call_strategy.
    { ticker = "AAPL"
    ; shares_held = 100
    ; conviction = 0.20
    ; iv_rank = 50.0
    ; spot_price = 100.0
    ; implied_vol = 0.30
    }

let test_earnings_block_suppresses () =
  let cfg = Sibyl_trading.Covered_call_strategy.default_config in
  (* No earnings in the tenor → the call is written. *)
  let allowed =
    Sibyl_trading.Covered_call_strategy.evaluate_candidate cfg passing_candidate
  in
  Alcotest.(check bool) "writes a call with no earnings in tenor" true (Option.is_some allowed);
  (* Earnings inside the option's tenor → suppressed (assignment-gap risk). *)
  let blocked =
    Sibyl_trading.Covered_call_strategy.evaluate_candidate
      ~earnings_within_tenor:true cfg passing_candidate
  in
  Alcotest.(check bool) "suppressed across an earnings date" true (Option.is_none blocked)

let test_real_reader_rejects_stale_signal () =
  let base_dir = Core_unix.mkdtemp
      (Stdlib.Filename.get_temp_dir_name () ^/ "sibyl_cc_admission_") in
  let bridge = Sibyl_ipc.Bridge.create ~base_dir () in
  let current_stamp = "2026-09-17T12:00:00Z" in
  let clock () = Time_ns.of_string_with_utc_offset current_stamp in
  let timestamp seconds = Time_float.(to_string_iso8601_basic
    (sub (of_string_with_utc_offset current_stamp) (Span.of_sec seconds)) ~zone:Zone.utc) in
  let market : Sibyl_ipc.Message.options_market_data =
    { ticker = "AAPL"; spot_price_cents = 10000; iv_30d = 0.30; rv_30d = 0.2
    ; iv_rank = 50.; iv_rv_spread = 0.1; gex_sign = 1; gex_zscore = 0.; max_pain_cents = 10000
    ; si_float_pct = 0.; squeeze_score = 0.; pc_ratio = 1.; inst_net_buying = 0.
    ; insider_conviction = 0.; analyst_consensus = 0.; seasonal_return = 0.; dcf_upside = 0.
    ; conviction = 0.2; shares_held = 100; updated_at = current_stamp; chain_greeks = [] } in
  let markets : Sibyl_ipc.Message.options_market_data_queue = { tickers = [market]; updated_at = current_stamp } in
  Out_channel.write_all (base_dir ^/ "options_market_data.json")
    ~data:(Yojson.Safe.to_string (Sibyl_ipc.Message.yojson_of_options_market_data_queue markets));
  let config = { Sibyl_trading.Covered_call_strategy.default_config with signal_max_age_s = 90. } in
  let strategy = Sibyl_trading.Covered_call_strategy.create_strategy ~now:clock ~config ~bridge () in
  List.iter [("2000-01-01T00:00:00Z", current_stamp, 0.2, 0); ("bad", current_stamp, 0.2, 0);
             ("2099-01-01T00:00:00Z", current_stamp, 0.2, 0); (current_stamp, current_stamp, 0.2, 1);
             (current_stamp, current_stamp, -0.1, 0); (current_stamp, "bad", 0.2, 0);
             (current_stamp, timestamp 1., 0.2, 0); (timestamp 91., current_stamp, 0.2, 0);
             (timestamp 90., current_stamp, 0.2, 1)]
    ~f:(fun (created_at, updated_at, confidence, expected) ->
    let queue : Sibyl_ipc.Message.signal_queue =
      { signals = [{ instrument = "AAPL"; side = "BUY"; confidence
                   ; regime = 0; source = "test"; created_at }]
      ; updated_at; correlation_id = None } in
    Out_channel.write_all (base_dir ^/ "signals.json")
      ~data:(Yojson.Safe.to_string (Sibyl_ipc.Message.yojson_of_signal_queue queue));
    Alcotest.(check int) "actual reader requires fresh signal"
      expected
      (List.length (strategy.on_tick [] None)))

(* ── Runner ─────────────────────────── *)

let () =
  Alcotest.run
    "covered_call"
    [ ( "admission", [Alcotest.test_case "real_reader" `Quick test_real_reader_rejects_stale_signal] )
    ; ( "strike"
      , [ Alcotest.test_case "otm" `Quick test_optimal_strike_otm
        ; Alcotest.test_case "higher_vol" `Quick test_higher_vol_higher_strike
        ; Alcotest.test_case "atm_factor" `Quick test_atm_strike
        ; Alcotest.test_case "longer_tau" `Quick test_longer_tau_higher_strike
        ] )
    ; ( "premium"
      , [ Alcotest.test_case "positive" `Quick test_premium_positive
        ; Alcotest.test_case "breakeven" `Quick test_breakeven_below_spot
        ; Alcotest.test_case "max_profit" `Quick test_max_profit_positive
        ] )
    ; ( "earnings_gate"
      , [ Alcotest.test_case "blocks_across_earnings" `Quick test_earnings_block_suppresses
        ] )
    ]
