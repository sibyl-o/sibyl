(** Tests for greeks_validator.ml — input/output bounds checking for BS. *)

open! Core
open Sibyl_risk.Greeks_validator

(* ── Helpers ─────────────────────────────────── *)

let mk_greeks ?(delta = 0.5) ?(gamma = 0.01) ?(vega = 10.0) ?(theta = -5.0) () : Sibyl_contract.Greeks.t =
  { delta; gamma; theta; vega; rho = 0.0 }

let inst = "BTC-20260401-100000-C"

(* ── 1. Valid inputs → empty ─────────────────── *)

let test_validate_inputs_all_ok () =
  let vs = validate_inputs default_bounds ~spot:100.0 ~vol:0.20 ~tte:0.5 ~instrument:inst in
  Alcotest.(check int) "no violations" 0 (List.length vs)

(* ── 2. Bad spot ─────────────────────────────── *)

let test_validate_inputs_bad_spot () =
  let vs = validate_inputs default_bounds ~spot:0.001 ~vol:0.20 ~tte:0.5 ~instrument:inst in
  Alcotest.(check int) "1 violation" 1 (List.length vs);
  Alcotest.(check string) "field = spot" "spot" (List.hd_exn vs).field

(* ── 3. Bad vol ──────────────────────────────── *)

let test_validate_inputs_bad_vol () =
  (* vol = 0 *)
  let vs1 = validate_inputs default_bounds ~spot:100.0 ~vol:0.0 ~tte:0.5 ~instrument:inst in
  Alcotest.(check int) "vol=0 violation" 1 (List.length vs1);
  (* vol > max_vol *)
  let vs2 = validate_inputs default_bounds ~spot:100.0 ~vol:6.0 ~tte:0.5 ~instrument:inst in
  Alcotest.(check int) "vol>max violation" 1 (List.length vs2)

(* ── 4. Bad tte ──────────────────────────────── *)

let test_validate_inputs_bad_tte () =
  let vs = validate_inputs default_bounds ~spot:100.0 ~vol:0.20 ~tte:0.0001 ~instrument:inst in
  Alcotest.(check int) "1 violation" 1 (List.length vs);
  Alcotest.(check string) "field = tte" "tte" (List.hd_exn vs).field

(* ── 5. Greeks within bounds ─────────────────── *)

let test_validate_greeks_within_bounds () =
  let greeks = mk_greeks ~delta:0.5 ~gamma:0.01 ~vega:10.0 ~theta:(-5.0) () in
  let vs = validate_greeks default_bounds ~greeks ~quantity:1 ~instrument:inst in
  Alcotest.(check int) "no violations" 0 (List.length vs)

(* ── 6. Delta per unit too large ─────────────── *)

let test_validate_greeks_exceeded () =
  let greeks = mk_greeks ~delta:2.0 () in
  let vs = validate_greeks default_bounds ~greeks ~quantity:1 ~instrument:inst in
  Alcotest.(check bool) "has violations" true (List.length vs > 0);
  Alcotest.(check string) "field = delta" "delta" (List.hd_exn vs).field

(* ── 7. Clamp reduces oversized Greeks ───────── *)

let test_clamp_greeks_reduces () =
  let greeks = mk_greeks ~delta:3.0 ~gamma:0.5 () in
  let clamped = clamp_greeks default_bounds ~greeks ~quantity:1 in
  Alcotest.(check bool) "delta clamped" true
    (Float.(Float.abs clamped.delta <= default_bounds.max_abs_delta_per_unit));
  Alcotest.(check bool) "gamma clamped" true
    (Float.(Float.abs clamped.gamma <= default_bounds.max_abs_gamma_per_unit))

(* ── 8. validated_greeks with clamp=true ─────── *)

let test_validated_greeks_clamp_mode () =
  let greeks = mk_greeks ~delta:5.0 () in
  let clamped_g, violations =
    validated_greeks default_bounds ~greeks ~quantity:1 ~instrument:inst ~clamp:true
  in
  Alcotest.(check bool) "has violations" true (List.length violations > 0);
  Alcotest.(check bool) "delta was clamped" true
    (Float.(Float.abs clamped_g.delta <= default_bounds.max_abs_delta_per_unit))

(* ── Runner ──────────────────────────────────── *)

let () =
  Alcotest.run
    "greeks_validator"
    [ ( "inputs"
      , [ Alcotest.test_case "all_ok" `Quick test_validate_inputs_all_ok
        ; Alcotest.test_case "bad_spot" `Quick test_validate_inputs_bad_spot
        ; Alcotest.test_case "bad_vol" `Quick test_validate_inputs_bad_vol
        ; Alcotest.test_case "bad_tte" `Quick test_validate_inputs_bad_tte
        ] )
    ; ( "greeks"
      , [ Alcotest.test_case "within_bounds" `Quick test_validate_greeks_within_bounds
        ; Alcotest.test_case "exceeded" `Quick test_validate_greeks_exceeded
        ; Alcotest.test_case "clamp_reduces" `Quick test_clamp_greeks_reduces
        ; Alcotest.test_case "validated_clamp" `Quick test_validated_greeks_clamp_mode
        ] )
    ]
