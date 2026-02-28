(** Tests for greeks_risk.ml — portfolio-level Greeks limits and concentration. *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_risk.Greeks_risk

(* ── Helpers ─────────────────────────────────── *)

let mk_greeks ?(delta = 0.0) ?(gamma = 0.0) ?(vega = 0.0) () : Sibyl_contract.Greeks.t =
  { delta; gamma; theta = 0.0; vega; rho = 0.0 }

let mk_position underlying qty price =
  let instrument =
    Future { underlying; expiry = Perpetual; multiplier = 1; tick_size_cents = 1; exchange = Deribit }
  in
  { instrument; quantity = qty; avg_price_cents = price; unrealized_pnl_cents = 0 }

(* ── 1. All within limits → empty ──────────── *)

let test_check_greeks_all_within () =
  let g = mk_greeks ~delta:50.0 ~gamma:20.0 ~vega:5000.0 () in
  let violations = check_greeks g default_limits in
  Alcotest.(check int) "no violations" 0 (List.length violations)

(* ── 2. Delta exceeded ─────────────────────── *)

let test_check_greeks_delta_exceeded () =
  let g = mk_greeks ~delta:150.0 () in
  let violations = check_greeks g default_limits in
  Alcotest.(check int) "1 violation" 1 (List.length violations);
  match List.hd_exn violations with
  | Delta_exceeded { current; limit } ->
    Alcotest.(check (float 0.01)) "current" 150.0 current;
    Alcotest.(check (float 0.01)) "limit" 100.0 limit
  | _ -> Alcotest.fail "expected Delta_exceeded"

(* ── 3. Gamma exceeded ─────────────────────── *)

let test_check_greeks_gamma_exceeded () =
  let g = mk_greeks ~gamma:60.0 () in
  let violations = check_greeks g default_limits in
  Alcotest.(check int) "1 violation" 1 (List.length violations);
  match List.hd_exn violations with
  | Gamma_exceeded _ -> ()
  | _ -> Alcotest.fail "expected Gamma_exceeded"

(* ── 4. Vega exceeded ──────────────────────── *)

let test_check_greeks_vega_exceeded () =
  let g = mk_greeks ~vega:15000.0 () in
  let violations = check_greeks g default_limits in
  Alcotest.(check int) "1 violation" 1 (List.length violations);
  match List.hd_exn violations with
  | Vega_exceeded _ -> ()
  | _ -> Alcotest.fail "expected Vega_exceeded"

(* ── 5. Multiple violations ────────────────── *)

let test_check_greeks_multiple_violations () =
  let g = mk_greeks ~delta:200.0 ~gamma:80.0 ~vega:20000.0 () in
  let violations = check_greeks g default_limits in
  Alcotest.(check int) "3 violations" 3 (List.length violations)

(* ── 6. Negative delta exceeding limit ─────── *)

let test_check_greeks_negative_delta () =
  let g = mk_greeks ~delta:(-150.0) () in
  let violations = check_greeks g default_limits in
  Alcotest.(check int) "negative delta violation" 1 (List.length violations);
  match List.hd_exn violations with
  | Delta_exceeded { current; _ } ->
    Alcotest.(check (float 0.01)) "current = -150" (-150.0) current
  | _ -> Alcotest.fail "expected Delta_exceeded"

(* ── 7. Exact boundary passes (> not >=) ───── *)

let test_check_greeks_exact_boundary () =
  let g = mk_greeks ~delta:100.0 ~gamma:50.0 ~vega:10000.0 () in
  let violations = check_greeks g default_limits in
  Alcotest.(check int) "exact boundary passes" 0 (List.length violations)

(* ── 8. Concentration under limit ──────────── *)

let test_concentration_pass () =
  let positions = [ mk_position "BTC" 1 1000_00; mk_position "ETH" 1 500_00 ] in
  let violations = check_concentration positions 10000_00 default_limits in
  Alcotest.(check int) "no concentration violation" 0 (List.length violations)

(* ── 9. Concentration exceeded ─────────────── *)

let test_concentration_exceeded () =
  let positions = [ mk_position "BTC" 1 5000_00 ] in
  let violations = check_concentration positions 10000_00 default_limits in
  (* BTC = 5000/10000 = 50% > 30% limit *)
  Alcotest.(check int) "1 concentration violation" 1 (List.length violations);
  match List.hd_exn violations with
  | Concentration_exceeded { underlying; _ } ->
    Alcotest.(check string) "underlying" "BTC" underlying
  | _ -> Alcotest.fail "expected Concentration_exceeded"

(* ── 10. Zero equity guard ─────────────────── *)

let test_concentration_zero_equity () =
  let positions = [ mk_position "BTC" 1 5000_00 ] in
  let violations = check_concentration positions 0 default_limits in
  Alcotest.(check int) "zero equity → empty" 0 (List.length violations)

(* ── Runner ──────────────────────────────────── *)

let () =
  Alcotest.run
    "greeks_risk"
    [ ( "check_greeks"
      , [ Alcotest.test_case "all_within" `Quick test_check_greeks_all_within
        ; Alcotest.test_case "delta_exceeded" `Quick test_check_greeks_delta_exceeded
        ; Alcotest.test_case "gamma_exceeded" `Quick test_check_greeks_gamma_exceeded
        ; Alcotest.test_case "vega_exceeded" `Quick test_check_greeks_vega_exceeded
        ; Alcotest.test_case "multiple_violations" `Quick test_check_greeks_multiple_violations
        ; Alcotest.test_case "negative_delta" `Quick test_check_greeks_negative_delta
        ; Alcotest.test_case "exact_boundary" `Quick test_check_greeks_exact_boundary
        ] )
    ; ( "concentration"
      , [ Alcotest.test_case "pass" `Quick test_concentration_pass
        ; Alcotest.test_case "exceeded" `Quick test_concentration_exceeded
        ; Alcotest.test_case "zero_equity" `Quick test_concentration_zero_equity
        ] )
    ]
