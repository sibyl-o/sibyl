(** Tests for put_write_strategy.ml — pure planner for Track B.

    Covers every gate: VIX max, VVIX trend, drawdown kill, Monday
    entry, and tail-hedge trigger. *)

open! Core

let cfg = Sibyl_trading.Put_write_strategy.default_config

let mk_input ~vix ~vvix_up ~dd ~monday =
  Sibyl_trading.Put_write_strategy.{
    vix;
    vvix_trend_up_days = vvix_up;
    realized_drawdown_pct = dd;
    is_monday = monday;
  }

(* ── Entry fires when all gates pass ─────────────────── *)

let test_emits_sell_put_in_normal_regime () =
  let input = mk_input ~vix:18.0 ~vvix_up:1 ~dd:0.02 ~monday:true in
  match Sibyl_trading.Put_write_strategy.decide ~config:cfg ~input with
  | Sell_put { target_delta; dte; add_tail_hedge } ->
    Alcotest.(check (float 0.001)) "delta 0.10" 0.10 target_delta;
    Alcotest.(check int) "dte 30" 30 dte;
    (* VIX=18 is at the boundary; vix_tail_hedge_max=18.0 means < 18, so hedge=false *)
    Alcotest.(check bool) "no tail hedge at boundary" false add_tail_hedge
  | No_trade reason ->
    Alcotest.failf "expected Sell_put, got No_trade:%s" reason

(* ── Tail hedge fires when VIX < 18 ─────────────────── *)

let test_tail_hedge_when_vix_low () =
  let input = mk_input ~vix:14.5 ~vvix_up:0 ~dd:0.0 ~monday:true in
  match Sibyl_trading.Put_write_strategy.decide ~config:cfg ~input with
  | Sell_put { add_tail_hedge; _ } ->
    Alcotest.(check bool) "tail hedge when VIX<18" true add_tail_hedge
  | No_trade _ -> Alcotest.fail "expected Sell_put"

(* ── VIX above threshold → stand down ─────────────────── *)

let test_stand_down_when_vix_high () =
  let input = mk_input ~vix:32.0 ~vvix_up:0 ~dd:0.0 ~monday:true in
  match Sibyl_trading.Put_write_strategy.decide ~config:cfg ~input with
  | No_trade reason ->
    Alcotest.(check bool) "vix_above_max in reason" true
      (String.is_substring reason ~substring:"vix_above_max")
  | Sell_put _ -> Alcotest.fail "expected No_trade"

(* ── VVIX trend blocks entry ────────────────────────── *)

let test_stand_down_on_vvix_trend () =
  let input = mk_input ~vix:16.0 ~vvix_up:3 ~dd:0.0 ~monday:true in
  match Sibyl_trading.Put_write_strategy.decide ~config:cfg ~input with
  | No_trade reason ->
    Alcotest.(check bool) "vvix_rising in reason" true
      (String.is_substring reason ~substring:"vvix_rising")
  | Sell_put _ -> Alcotest.fail "expected No_trade"

(* ── Drawdown kill-switch has highest priority ─────── *)

let test_drawdown_kill_takes_priority () =
  (* Even with perfect VIX/VVIX/Monday, a >12% drawdown aborts. *)
  let input = mk_input ~vix:15.0 ~vvix_up:0 ~dd:0.13 ~monday:true in
  match Sibyl_trading.Put_write_strategy.decide ~config:cfg ~input with
  | No_trade reason ->
    Alcotest.(check bool) "kill_switch prefix" true
      (String.is_prefix reason ~prefix:"kill_switch:drawdown")
  | Sell_put _ -> Alcotest.fail "expected No_trade"

(* ── Non-Monday day → no entry ─────────────────────── *)

let test_no_entry_outside_monday () =
  let input = mk_input ~vix:16.0 ~vvix_up:0 ~dd:0.02 ~monday:false in
  match Sibyl_trading.Put_write_strategy.decide ~config:cfg ~input with
  | No_trade reason ->
    Alcotest.(check string) "reason" "not_monday_entry_window" reason
  | Sell_put _ -> Alcotest.fail "expected No_trade"

(* ── Cash reservation helper ───────────────────────── *)

let test_cash_reservation_capped_by_bankroll () =
  (* strike $5000 × 100 multiplier = $500k assignment notional.
     bankroll $100k × 0.70 = $70k cap → should return $70k. *)
  let reserved = Sibyl_trading.Put_write_strategy.cash_reserved_for_put
    ~strike:5000.0 ~bankroll_usd:100_000.0 ~config:cfg in
  Alcotest.(check (float 0.01)) "capped by bankroll" 70_000.0 reserved

let test_cash_reservation_capped_by_strike () =
  (* strike $100 × 100 = $10k assignment notional.
     bankroll $100k × 0.70 = $70k cap.
     min = $10k. *)
  let reserved = Sibyl_trading.Put_write_strategy.cash_reserved_for_put
    ~strike:100.0 ~bankroll_usd:100_000.0 ~config:cfg in
  Alcotest.(check (float 0.01)) "capped by strike" 10_000.0 reserved

(* ── VIX regime labels ───────────────────────────── *)

let test_vix_regime_labels () =
  Alcotest.(check string) "complacent"
    "complacent" (Sibyl_trading.Put_write_strategy.vix_regime 10.0);
  Alcotest.(check string) "normal"
    "normal" (Sibyl_trading.Put_write_strategy.vix_regime 17.0);
  Alcotest.(check string) "elevated"
    "elevated" (Sibyl_trading.Put_write_strategy.vix_regime 25.0);
  Alcotest.(check string) "stressed"
    "stressed" (Sibyl_trading.Put_write_strategy.vix_regime 35.0)

(* ── Runner ─────────────────────────────────────── *)

let () =
  Alcotest.run
    "put_write_strategy"
    [ ( "entry_gates"
      , [ Alcotest.test_case "normal regime" `Quick test_emits_sell_put_in_normal_regime
        ; Alcotest.test_case "tail hedge low VIX" `Quick test_tail_hedge_when_vix_low
        ; Alcotest.test_case "vix too high" `Quick test_stand_down_when_vix_high
        ; Alcotest.test_case "vvix trend" `Quick test_stand_down_on_vvix_trend
        ; Alcotest.test_case "not monday" `Quick test_no_entry_outside_monday
        ] )
    ; ( "kill_switch"
      , [ Alcotest.test_case "drawdown priority" `Quick test_drawdown_kill_takes_priority
        ] )
    ; ( "sizing"
      , [ Alcotest.test_case "bankroll cap" `Quick test_cash_reservation_capped_by_bankroll
        ; Alcotest.test_case "strike cap" `Quick test_cash_reservation_capped_by_strike
        ; Alcotest.test_case "regime labels" `Quick test_vix_regime_labels
        ] )
    ]
