(** Tests for the iron-condor true net-Greeks gate input.

    Pins that portfolio_greeks now reflects REAL Black-Scholes net exposure
    (delta-neutral / short-gamma / short-vega / positive-theta when centered, and
    spot-sensitive as the underlying drifts toward a short strike) instead of the
    previous count×constant placeholder fed into the live risk ladder. *)

open! Core

module Ic = Sibyl_trading.Iron_condor_strategy

let mk_ic ?(contracts = 1) ?(spot_at_open = 100.0) ?(sigma_at_open = 0.30) ~sp ~sc ~lp ~lc () :
    Ic.ic_position =
  { underlying = "TEST"
  ; short_put_strike = sp
  ; short_call_strike = sc
  ; long_put_strike = lp
  ; long_call_strike = lc
  ; net_credit_cents = 150
  ; contracts
  ; opened_at = "2026-06-20T00:00:00.000000Z"
  ; spot_at_open
  ; sigma_at_open
  }

(* A symmetric iron condor centered at 100: short 90/110, long wings 85/115. *)
let centered = mk_ic ~sp:90.0 ~sc:110.0 ~lp:85.0 ~lc:115.0 ()
let tau = 45.0 /. 365.0

(* ── Signature greeks: delta-neutral, short gamma/vega, positive theta ── *)

let test_centered_is_delta_neutral () =
  let g = Ic.ic_net_greeks ~spot:100.0 ~sigma:0.30 ~tau centered in
  Alcotest.(check bool) "centered IC is ~delta-neutral" true Float.(abs g.delta < 5.0)

let test_short_gamma () =
  let g = Ic.ic_net_greeks ~spot:100.0 ~sigma:0.30 ~tau centered in
  Alcotest.(check bool) "IC is short gamma" true Float.(g.gamma < 0.0)

let test_short_vega () =
  let g = Ic.ic_net_greeks ~spot:100.0 ~sigma:0.30 ~tau centered in
  Alcotest.(check bool) "IC is short vega" true Float.(g.vega < 0.0)

let test_positive_theta () =
  let g = Ic.ic_net_greeks ~spot:100.0 ~sigma:0.30 ~tau centered in
  Alcotest.(check bool) "IC is positive theta" true Float.(g.theta > 0.0)

(* ── The whole point: greeks now move with spot (the old constant did not) ── *)

let test_spot_drift_moves_greeks () =
  let g_center = Ic.ic_net_greeks ~spot:100.0 ~sigma:0.30 ~tau centered in
  (* delta was a hardcoded 0.0 before; it now tracks spot. As spot rises toward
     the short call (110) the condor becomes net short-delta — directional risk
     the old count×constant placeholder was blind to. (Net gamma is NOT monotone
     in spot for a condor: the long wing offsets the short strike's gamma, which
     is exactly why a condor caps tail risk — so we assert delta, not |gamma|.) *)
  let g_drift = Ic.ic_net_greeks ~spot:108.0 ~sigma:0.30 ~tau centered in
  Alcotest.(check bool) "delta drops as spot nears the short call" true
    Float.(g_drift.delta < g_center.delta);
  Alcotest.(check bool) "delta exposure is material (old constant reported 0)" true
    Float.(abs g_drift.delta > 5.0)

(* ── Scaling: greeks are linear in contracts ── *)

let test_scales_with_contracts () =
  let g1 = Ic.ic_net_greeks ~spot:100.0 ~sigma:0.30 ~tau centered in
  let g2 =
    Ic.ic_net_greeks ~spot:100.0 ~sigma:0.30 ~tau
      (mk_ic ~contracts:2 ~sp:90.0 ~sc:110.0 ~lp:85.0 ~lc:115.0 ())
  in
  Alcotest.(check (float 1e-6)) "gamma doubles with 2 contracts" (2.0 *. g1.gamma) g2.gamma

(* ── Un-backfilled strikes contribute nothing (no poisoning) ── *)

let test_zero_strikes_are_zero_greeks () =
  let g =
    Ic.ic_net_greeks ~spot:100.0 ~sigma:0.30 ~tau
      (mk_ic ~sp:0.0 ~sc:0.0 ~lp:0.0 ~lc:0.0 ())
  in
  let feq a b = Float.(abs (a -. b) < 1e-12) in
  Alcotest.(check bool) "all-zero strikes → zero greeks" true
    (feq g.delta 0.0 && feq g.gamma 0.0 && feq g.vega 0.0 && feq g.theta 0.0)

(* ── tau_remaining: decays and floors ── *)

let test_tau_fresh_is_full_dte () =
  let now_iso =
    Time_float.to_string_iso8601_basic (Time_float.now ()) ~zone:Time_float.Zone.utc
  in
  let t = Ic.tau_remaining ~target_dte_days:45 ~opened_at:now_iso in
  Alcotest.(check (float 1e-3)) "fresh position → ~45/365" (45.0 /. 365.0) t

let test_tau_floors_at_one_day () =
  (* Opened long ago → remaining DTE floored at 1 day so BS tte stays > 0. *)
  let t = Ic.tau_remaining ~target_dte_days:45 ~opened_at:"2000-01-01T00:00:00.000000Z" in
  Alcotest.(check (float 1e-9)) "stale position → floored at 1 day" (1.0 /. 365.0) t

let test_tau_unparseable_is_full_dte () =
  let t = Ic.tau_remaining ~target_dte_days:45 ~opened_at:"not-a-timestamp" in
  Alcotest.(check (float 1e-9)) "unparseable → no decay" (45.0 /. 365.0) t

let () =
  Alcotest.run "iron_condor"
    [ ( "net_greeks_signature"
      , [ Alcotest.test_case "delta_neutral" `Quick test_centered_is_delta_neutral
        ; Alcotest.test_case "short_gamma" `Quick test_short_gamma
        ; Alcotest.test_case "short_vega" `Quick test_short_vega
        ; Alcotest.test_case "positive_theta" `Quick test_positive_theta
        ] )
    ; ( "spot_sensitivity"
      , [ Alcotest.test_case "drift_moves_greeks" `Quick test_spot_drift_moves_greeks
        ; Alcotest.test_case "scales_with_contracts" `Quick test_scales_with_contracts
        ; Alcotest.test_case "zero_strikes_zero_greeks" `Quick test_zero_strikes_are_zero_greeks
        ] )
    ; ( "tau_remaining"
      , [ Alcotest.test_case "fresh_full_dte" `Quick test_tau_fresh_is_full_dte
        ; Alcotest.test_case "floors_one_day" `Quick test_tau_floors_at_one_day
        ; Alcotest.test_case "unparseable_full_dte" `Quick test_tau_unparseable_is_full_dte
        ] )
    ]
