(** Tests for pre-cycle margin utilization gate. *)

open! Core
open Sibyl_risk.Margin_gate

let default = default_config

(* Test 1: below warn → approved, scale=1.0 *)
let test_below_warn () =
  let r = check default ~margin_used_cents:3000 ~total_equity_cents:10000 in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale" 1.0 r.scale;
  Alcotest.(check (float 0.01)) "pct" 0.30 r.margin_used_pct

(* Test 2: at warn → approved, scale=1.0 (boundary: just entering scaling zone) *)
let test_at_warn () =
  let r = check default ~margin_used_cents:6000 ~total_equity_cents:10000 in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale=1 at boundary" 1.0 r.scale;
  (* Just above warn → scale starts decreasing *)
  let r2 = check default ~margin_used_cents:6500 ~total_equity_cents:10000 in
  Alcotest.(check bool) "above warn: scale<1" true Float.(r2.scale < 1.0)

(* Test 3: between warn and block → approved, interpolated scale *)
let test_between_warn_block () =
  let r = check default ~margin_used_cents:7000 ~total_equity_cents:10000 in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check bool) "scale<1" true Float.(r.scale < 1.0);
  Alcotest.(check bool) "scale>min" true Float.(r.scale >= default.min_scale);
  Alcotest.(check (float 0.01)) "pct" 0.70 r.margin_used_pct

(* Test 4: at block → blocked *)
let test_at_block () =
  let r = check default ~margin_used_cents:8000 ~total_equity_cents:10000 in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check (float 0.01)) "scale" 0.0 r.scale

(* Test 5: above block → blocked *)
let test_above_block () =
  let r = check default ~margin_used_cents:9500 ~total_equity_cents:10000 in
  Alcotest.(check bool) "blocked" false r.approved

(* Test 6: zero equity → blocked *)
let test_zero_equity () =
  let r = check default ~margin_used_cents:0 ~total_equity_cents:0 in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check string) "reason" "zero equity" r.reason

(* Test 7: near block → scale >= min_scale *)
let test_scale_floor () =
  (* Just below block threshold: 79.9% *)
  let r = check default ~margin_used_cents:7990 ~total_equity_cents:10000 in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check bool) "scale>=min" true Float.(r.scale >= default.min_scale)

(* Test 8: linear interpolation verification *)
let test_linear_interpolation () =
  (* Midpoint of warn→block: 0.70 should give scale ≈ 0.65 (midpoint of 1.0→0.3) *)
  let r = check default ~margin_used_cents:7000 ~total_equity_cents:10000 in
  let expected_scale = 1.0 -. 0.5 *. (1.0 -. default.min_scale) in
  Alcotest.(check (float 0.02)) "midpoint scale" expected_scale r.scale

(* Test 9: custom thresholds *)
let test_custom_thresholds () =
  let config = { warn_threshold = 0.40; block_threshold = 0.60
               ; min_scale = 0.10; enabled = true } in
  let r = check config ~margin_used_cents:5000 ~total_equity_cents:10000 in
  Alcotest.(check bool) "approved at 50% (custom)" true r.approved;
  Alcotest.(check bool) "scaled" true Float.(r.scale < 1.0);
  let r2 = check config ~margin_used_cents:6000 ~total_equity_cents:10000 in
  Alcotest.(check bool) "blocked at 60% (custom)" false r2.approved

(* Test 10: disabled → always approved *)
let test_disabled () =
  let config = { default with enabled = false } in
  let r = check config ~margin_used_cents:9500 ~total_equity_cents:10000 in
  Alcotest.(check bool) "approved when disabled" true r.approved;
  Alcotest.(check (float 0.01)) "scale=1 when disabled" 1.0 r.scale

let () =
  Alcotest.run
    "margin_gate"
    [ ( "thresholds"
      , [ Alcotest.test_case "below_warn" `Quick test_below_warn
        ; Alcotest.test_case "at_warn" `Quick test_at_warn
        ; Alcotest.test_case "between" `Quick test_between_warn_block
        ; Alcotest.test_case "at_block" `Quick test_at_block
        ; Alcotest.test_case "above_block" `Quick test_above_block
        ; Alcotest.test_case "zero_equity" `Quick test_zero_equity
        ] )
    ; ( "scaling"
      , [ Alcotest.test_case "floor" `Quick test_scale_floor
        ; Alcotest.test_case "linear" `Quick test_linear_interpolation
        ] )
    ; ( "config"
      , [ Alcotest.test_case "custom" `Quick test_custom_thresholds
        ; Alcotest.test_case "disabled" `Quick test_disabled
        ] )
    ]
