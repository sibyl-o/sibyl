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

(* ── Runner ─────────────────────────── *)

let () =
  Alcotest.run
    "covered_call"
    [ ( "strike"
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
