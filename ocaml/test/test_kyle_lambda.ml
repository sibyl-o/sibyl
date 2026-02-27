(** Tests for Kyle's Lambda market impact estimator. *)

open! Core

let default = Sibyl_trading.Kyle_lambda.default_config

(* ── Test 1: Fresh estimator has no lambda ── *)

let test_create () =
  let t = Sibyl_trading.Kyle_lambda.create () in
  Alcotest.(check bool) "no lambda" true
    (Option.is_none (Sibyl_trading.Kyle_lambda.lambda t))

(* ── Test 2: Below min_observations → no fit ── *)

let test_below_min () =
  let config = { default with min_observations = 10 } in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  for i = 1 to 9 do
    let v = Float.of_int i in
    Sibyl_trading.Kyle_lambda.update t ~price_change:(v *. 0.5) ~signed_volume:v
  done;
  Alcotest.(check bool) "no lambda" true
    (Option.is_none (Sibyl_trading.Kyle_lambda.lambda t))

(* ── Test 3: Fits after reaching min_observations ── *)

let test_fits_after_min () =
  let config = { default with min_observations = 5 } in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  for i = 1 to 5 do
    let v = Float.of_int i in
    Sibyl_trading.Kyle_lambda.update t ~price_change:(v *. 2.0) ~signed_volume:v
  done;
  Alcotest.(check bool) "has lambda" true
    (Option.is_some (Sibyl_trading.Kyle_lambda.lambda t))

(* ── Test 4: n_observations tracks count ── *)

let test_n_observations () =
  let t = Sibyl_trading.Kyle_lambda.create () in
  Alcotest.(check int) "empty" 0 (Sibyl_trading.Kyle_lambda.n_observations t);
  Sibyl_trading.Kyle_lambda.update t ~price_change:1.0 ~signed_volume:1.0;
  Alcotest.(check int) "one" 1 (Sibyl_trading.Kyle_lambda.n_observations t);
  Sibyl_trading.Kyle_lambda.update t ~price_change:2.0 ~signed_volume:2.0;
  Alcotest.(check int) "two" 2 (Sibyl_trading.Kyle_lambda.n_observations t)

(* ── Test 5: Default config values ── *)

let test_default_config () =
  Alcotest.(check int) "window" 100 default.window;
  Alcotest.(check int) "min_observations" 20 default.min_observations;
  Alcotest.(check (float 1e-12)) "regularization" 1e-8 default.regularization

(* ── Test 6: Custom config ── *)

let test_custom_config () =
  let config : Sibyl_trading.Kyle_lambda.config =
    { window = 50; min_observations = 10; regularization = 1e-4 }
  in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  Alcotest.(check int) "n_obs" 0 (Sibyl_trading.Kyle_lambda.n_observations t);
  Alcotest.(check bool) "no lambda" true
    (Option.is_none (Sibyl_trading.Kyle_lambda.lambda t))

(* ── Test 7: Single observation → no fit ── *)

let test_single_observation () =
  let config = { default with min_observations = 1 } in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  Sibyl_trading.Kyle_lambda.update t ~price_change:1.0 ~signed_volume:1.0;
  (* min_observations=1 but n < 2 guard prevents fit *)
  Alcotest.(check bool) "no lambda" true
    (Option.is_none (Sibyl_trading.Kyle_lambda.lambda t))

(* ── Test 8: Positive correlation → positive lambda ── *)

let test_positive_correlation () =
  let config = { default with min_observations = 5 } in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  (* ΔP = 0.3 * V + noise *)
  let data =
    [ (1.0, 0.32); (2.0, 0.58); (3.0, 0.91); (4.0, 1.25); (5.0, 1.48)
    ; (-1.0, -0.27); (-2.0, -0.63); (-3.0, -0.88); (0.5, 0.18); (1.5, 0.44) ]
  in
  List.iter data ~f:(fun (v, p) ->
    Sibyl_trading.Kyle_lambda.update t ~price_change:p ~signed_volume:v);
  let lam = Option.value_exn (Sibyl_trading.Kyle_lambda.lambda t) in
  Alcotest.(check bool) "positive lambda" true Float.(lam > 0.0)

(* ── Test 9: R² in valid range [0, 1] ── *)

let test_r_squared_range () =
  let config = { default with min_observations = 5 } in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  let data =
    [ (1.0, 0.5); (2.0, 1.1); (3.0, 1.4); (-1.0, -0.6); (-2.0, -0.9)
    ; (0.5, 0.3); (1.5, 0.8); (-0.5, -0.2); (4.0, 2.1); (-3.0, -1.6) ]
  in
  List.iter data ~f:(fun (v, p) ->
    Sibyl_trading.Kyle_lambda.update t ~price_change:p ~signed_volume:v);
  let r2 = Option.value_exn (Sibyl_trading.Kyle_lambda.r_squared t) in
  Alcotest.(check bool) "r2 >= 0" true Float.(r2 >= 0.0);
  Alcotest.(check bool) "r2 <= 1" true Float.(r2 <= 1.0 +. 1e-6)

(* ── Test 10: Perfect linear fit → R² ~ 1.0, lambda ~ 0.5 ── *)

let test_perfect_fit () =
  let config = { default with min_observations = 3; regularization = 0.0 } in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  (* ΔP = 0.5 * V exactly *)
  for i = 1 to 10 do
    let v = Float.of_int i in
    Sibyl_trading.Kyle_lambda.update t ~price_change:(0.5 *. v) ~signed_volume:v
  done;
  let lam = Option.value_exn (Sibyl_trading.Kyle_lambda.lambda t) in
  let r2 = Option.value_exn (Sibyl_trading.Kyle_lambda.r_squared t) in
  Alcotest.(check (float 1e-6)) "lambda ~ 0.5" 0.5 lam;
  Alcotest.(check (float 1e-6)) "r2 ~ 1.0" 1.0 r2

(* ── Test 11: All zero volume → degenerate, alpha fits mean ── *)

let test_zero_volume () =
  let config = { default with min_observations = 3; regularization = 1e-8 } in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  (* volume = 0 for all; ΔP varies → lambda meaningless *)
  List.iter [ 0.1; 0.2; 0.3; 0.15; 0.25 ] ~f:(fun p ->
    Sibyl_trading.Kyle_lambda.update t ~price_change:p ~signed_volume:0.0);
  (* Should still fit — the intercept captures mean(ΔP) *)
  let a = Option.value_exn (Sibyl_trading.Kyle_lambda.alpha t) in
  Alcotest.(check bool) "alpha near mean" true Float.(Float.abs (a -. 0.2) < 0.05)

(* ── Test 12: Negative volume → negative price change ── *)

let test_negative_volume () =
  let config = { default with min_observations = 3; regularization = 0.0 } in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  (* ΔP = 0.3 * V (negative V → negative ΔP) *)
  let data =
    [ (-5.0, -1.5); (-3.0, -0.9); (-1.0, -0.3); (2.0, 0.6); (4.0, 1.2) ]
  in
  List.iter data ~f:(fun (v, p) ->
    Sibyl_trading.Kyle_lambda.update t ~price_change:p ~signed_volume:v);
  let lam = Option.value_exn (Sibyl_trading.Kyle_lambda.lambda t) in
  Alcotest.(check (float 1e-4)) "lambda ~ 0.3" 0.3 lam

(* ── Test 13: Window eviction ── *)

let test_window_eviction () =
  let config = { default with window = 5; min_observations = 3 } in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  (* Fill 7 observations; window = 5 → oldest 2 evicted *)
  for i = 1 to 7 do
    let v = Float.of_int i in
    Sibyl_trading.Kyle_lambda.update t ~price_change:(v *. 0.5) ~signed_volume:v
  done;
  Alcotest.(check int) "capped at window" 5
    (Sibyl_trading.Kyle_lambda.n_observations t)

(* ── Test 14: Snapshot/restore roundtrip ── *)

let test_snapshot_restore () =
  let config = { default with min_observations = 3; regularization = 0.0 } in
  let t = Sibyl_trading.Kyle_lambda.create ~config () in
  for i = 1 to 5 do
    let v = Float.of_int i in
    Sibyl_trading.Kyle_lambda.update t ~price_change:(0.5 *. v) ~signed_volume:v
  done;
  let snap = Sibyl_trading.Kyle_lambda.snapshot t in
  (* Create fresh estimator and restore *)
  let t2 = Sibyl_trading.Kyle_lambda.create ~config () in
  Sibyl_trading.Kyle_lambda.restore t2 snap;
  let lam1 = Option.value_exn (Sibyl_trading.Kyle_lambda.lambda t) in
  let lam2 = Option.value_exn (Sibyl_trading.Kyle_lambda.lambda t2) in
  Alcotest.(check (float 1e-10)) "lambda matches" lam1 lam2;
  Alcotest.(check int) "n_obs matches" 5
    (Sibyl_trading.Kyle_lambda.n_observations t2)

(* ── Test 15: Restore empty JSON → no crash ── *)

let test_restore_empty () =
  let t = Sibyl_trading.Kyle_lambda.create () in
  Sibyl_trading.Kyle_lambda.restore t (`Assoc []);
  Alcotest.(check int) "empty buffer" 0
    (Sibyl_trading.Kyle_lambda.n_observations t);
  Alcotest.(check bool) "no lambda" true
    (Option.is_none (Sibyl_trading.Kyle_lambda.lambda t))

(* ── Runner ── *)

let () =
  Alcotest.run
    "kyle_lambda"
    [ ( "basic"
      , [ Alcotest.test_case "create" `Quick test_create
        ; Alcotest.test_case "below_min" `Quick test_below_min
        ; Alcotest.test_case "fits_after_min" `Quick test_fits_after_min
        ; Alcotest.test_case "n_observations" `Quick test_n_observations
        ; Alcotest.test_case "default_config" `Quick test_default_config
        ; Alcotest.test_case "custom_config" `Quick test_custom_config
        ; Alcotest.test_case "single_observation" `Quick test_single_observation
        ] )
    ; ( "estimation"
      , [ Alcotest.test_case "positive_correlation" `Quick test_positive_correlation
        ; Alcotest.test_case "r_squared_range" `Quick test_r_squared_range
        ; Alcotest.test_case "perfect_fit" `Quick test_perfect_fit
        ; Alcotest.test_case "zero_volume" `Quick test_zero_volume
        ; Alcotest.test_case "negative_volume" `Quick test_negative_volume
        ; Alcotest.test_case "window_eviction" `Quick test_window_eviction
        ] )
    ; ( "persistence"
      , [ Alcotest.test_case "snapshot_restore" `Quick test_snapshot_restore
        ; Alcotest.test_case "restore_empty" `Quick test_restore_empty
        ] )
    ]
