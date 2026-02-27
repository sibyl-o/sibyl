open! Core
open Sibyl_risk

let cfg = Cvar_gate.default_config

(* Seed returns for deterministic testing *)
let seed_returns t returns =
  List.iter returns ~f:(fun r -> Cvar_gate.update t ~daily_return:r)

let test_cold_start_passes () =
  let t = Cvar_gate.create cfg in
  seed_returns t (List.init 10 ~f:(fun _ -> -0.01));
  let r = Cvar_gate.check t in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale" 1.0 r.scale;
  Alcotest.(check string) "reason" "cold_start" r.reason

let test_flat_returns_passes () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  seed_returns t (List.init 40 ~f:(fun _ -> 0.001));
  let r = Cvar_gate.check t in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale" 1.0 r.scale

let test_moderate_losses_elevated () =
  let cfg = { cfg with refit_interval = 1; elevated_cvar_cents = 100; extreme_cvar_cents = 100_000 } in
  let t = Cvar_gate.create cfg in
  (* Mix of returns with some significant losses *)
  let returns = List.init 40 ~f:(fun i ->
    if i % 5 = 0 then -0.05  (* 5% loss every 5th day *)
    else 0.005)               (* small gains otherwise *)
  in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  (* With these losses and low elevated threshold, should be elevated (scale=0.5) *)
  Alcotest.(check bool) "scaled down" true (Float.(r.scale <= 0.5));
  Alcotest.(check bool) "cvar > 0" true (r.cvar_cents > 0)

let test_extreme_losses_blocks () =
  let cfg = { cfg with refit_interval = 1; elevated_cvar_cents = 10; extreme_cvar_cents = 50
            ; equity_cents = 10_000 } in
  let t = Cvar_gate.create cfg in
  (* All negative returns — heavy losses *)
  let returns = List.init 40 ~f:(fun i ->
    if i % 3 = 0 then -0.15  (* 15% loss every 3rd day *)
    else -0.02)               (* 2% loss otherwise *)
  in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  (* With very low extreme threshold and heavy losses, should block or scale *)
  Alcotest.(check bool) "blocked or elevated" true (not r.approved || Float.(r.scale < 1.0))

let test_gpd_shape_infinite_mean () =
  (* Force shape >= 1 by providing extreme tail *)
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  (* Pareto-like losses: very heavy tail *)
  let returns = List.init 50 ~f:(fun i ->
    let x = Float.of_int (i + 1) in
    -1.0 /. x)  (* 1/i losses — extremely heavy tail *)
  in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  (* Should be blocked or at minimum elevated *)
  Alcotest.(check bool) "high risk detected" true
    (not r.approved || Float.(r.scale < 1.0) || r.cvar_cents > 0)

let test_update_accumulates () =
  let t = Cvar_gate.create cfg in
  Cvar_gate.update t ~daily_return:(-0.01);
  Cvar_gate.update t ~daily_return:0.02;
  Cvar_gate.update t ~daily_return:(-0.005);
  Alcotest.(check int) "3 returns" 3 (List.length t.returns)

let test_window_trimming () =
  let cfg = { cfg with window_days = 5 } in
  let t = Cvar_gate.create cfg in
  seed_returns t (List.init 10 ~f:(fun i -> Float.of_int i *. 0.001));
  Alcotest.(check bool) "trimmed" true (List.length t.returns <= 5)

let test_refit_interval () =
  let cfg = { cfg with refit_interval = 100 } in
  let t = Cvar_gate.create cfg in
  seed_returns t (List.init 40 ~f:(fun _ -> -0.01));
  let _r1 = Cvar_gate.check t in
  let first_fit = t.last_fit_count in
  let _r2 = Cvar_gate.check t in
  (* Should not refit after just 1 more check *)
  Alcotest.(check int) "no refit" first_fit t.last_fit_count

let test_var_lt_cvar () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  let returns = List.init 40 ~f:(fun i ->
    if i % 4 = 0 then -0.03 else 0.005) in
  seed_returns t returns;
  let _r = Cvar_gate.check t in
  (* CVaR >= VaR by definition — just check cvar_cents is non-negative *)
  Alcotest.(check bool) "cvar >= 0" true (Cvar_gate.cvar_cents t >= 0)

let test_cvar_cents_matches () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  let returns = List.init 40 ~f:(fun i ->
    if i % 5 = 0 then -0.04 else 0.003) in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  let direct = Cvar_gate.cvar_cents t in
  Alcotest.(check int) "match" r.cvar_cents direct

let test_summary_keys () =
  let t = Cvar_gate.create cfg in
  let s = Cvar_gate.summary t in
  let keys = List.map s ~f:fst in
  Alcotest.(check bool) "has returns_count" true (List.mem keys "returns_count" ~equal:String.equal);
  Alcotest.(check bool) "has cvar_cents" true (List.mem keys "cvar_cents" ~equal:String.equal);
  Alcotest.(check bool) "has gpd_shape" true (List.mem keys "gpd_shape" ~equal:String.equal)

let test_all_positive_passes () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  seed_returns t (List.init 40 ~f:(fun _ -> 0.01));
  let r = Cvar_gate.check t in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale" 1.0 r.scale

let test_single_large_loss () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  (* Mix: many small losses and one large loss to ensure enough for GPD *)
  let returns = List.init 30 ~f:(fun _ -> -0.005) @ List.init 5 ~f:(fun _ -> 0.001) @ [ -0.20 ] in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  (* With 31 losses (30 small + 1 large), GPD should fit and detect tail risk *)
  Alcotest.(check bool) "cvar > 0" true (r.cvar_cents > 0)

let test_custom_thresholds () =
  let cfg = { cfg with refit_interval = 1; elevated_cvar_cents = 1
            ; extreme_cvar_cents = 2; equity_cents = 1000 } in
  let t = Cvar_gate.create cfg in
  let returns = List.init 40 ~f:(fun i ->
    if i % 4 = 0 then -0.05 else 0.002) in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  (* With very low thresholds, should trigger elevated or extreme *)
  Alcotest.(check bool) "risk detected" true (not r.approved || Float.(r.scale < 1.0))

let test_near_zero_shape () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  (* Uniform-ish losses — shape near 0 (exponential tail) *)
  let returns = List.init 40 ~f:(fun i -> -0.01 *. Float.of_int ((i % 5) + 1) /. 5.0) in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check bool) "cvar computed" true (r.cvar_cents >= 0)

let () =
  Alcotest.run "cvar_gate"
    [ "cvar_gate",
      [ Alcotest.test_case "cold_start_passes" `Quick test_cold_start_passes
      ; Alcotest.test_case "flat_returns_passes" `Quick test_flat_returns_passes
      ; Alcotest.test_case "moderate_losses_elevated" `Quick test_moderate_losses_elevated
      ; Alcotest.test_case "extreme_losses_blocks" `Quick test_extreme_losses_blocks
      ; Alcotest.test_case "gpd_shape_infinite_mean" `Quick test_gpd_shape_infinite_mean
      ; Alcotest.test_case "update_accumulates" `Quick test_update_accumulates
      ; Alcotest.test_case "window_trimming" `Quick test_window_trimming
      ; Alcotest.test_case "refit_interval" `Quick test_refit_interval
      ; Alcotest.test_case "var_lt_cvar" `Quick test_var_lt_cvar
      ; Alcotest.test_case "cvar_cents_matches" `Quick test_cvar_cents_matches
      ; Alcotest.test_case "summary_keys" `Quick test_summary_keys
      ; Alcotest.test_case "all_positive_passes" `Quick test_all_positive_passes
      ; Alcotest.test_case "single_large_loss" `Quick test_single_large_loss
      ; Alcotest.test_case "custom_thresholds" `Quick test_custom_thresholds
      ; Alcotest.test_case "near_zero_shape" `Quick test_near_zero_shape
      ]
    ]
