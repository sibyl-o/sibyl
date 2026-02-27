(** Tests for Bouchaud power-law transient impact model. *)

open! Core

let default = Sibyl_trading.Propagator.default_config

let float_eps = Alcotest.float 1e-6

(* ── Config tests ── *)

let test_defaults () =
  Alcotest.(check (float 1e-10)) "eta" 1.0 default.eta;
  Alcotest.(check (float 1e-10)) "delta" 0.5 default.delta;
  Alcotest.(check (float 1e-10)) "gamma" 0.5 default.gamma;
  Alcotest.(check int) "min_calibration_fills" 20 default.min_calibration_fills;
  Alcotest.(check int) "recalibrate_interval" 100 default.recalibrate_interval;
  Alcotest.(check (float 1e-10)) "regularization" 1e-6 default.regularization

let test_create () =
  let t = Sibyl_trading.Propagator.create () in
  Alcotest.(check bool) "not calibrated" false t.calibrated;
  Alcotest.(check int) "no fills" 0 t.fills_since_calibration;
  Alcotest.(check (list pass)) "no observations" [] t.observations

let test_custom_config () =
  let config : Sibyl_trading.Propagator.config =
    { eta = 2.0; delta = 0.7; gamma = 0.3
    ; min_calibration_fills = 50; recalibrate_interval = 200
    ; regularization = 1e-4
    }
  in
  let t = Sibyl_trading.Propagator.create ~config () in
  Alcotest.(check (float 1e-10)) "custom eta" 2.0 t.config.eta;
  Alcotest.(check (float 1e-10)) "custom delta" 0.7 t.config.delta;
  Alcotest.(check int) "custom min_fills" 50 t.config.min_calibration_fills

(* ── Prediction tests ── *)

let test_basic_prediction () =
  (* eta=1.0, delta=0.5, gamma=0.5: impact = 1.0 * 0.01^0.5 * 1.0^(-0.5) = 0.1 *)
  let t = Sibyl_trading.Propagator.create () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps t
    ~order_size_frac:0.01 ~time_horizon_s:1.0 in
  Alcotest.(check (float 1e-6)) "basic impact" 0.1 impact

let test_larger_more_impact () =
  let t = Sibyl_trading.Propagator.create () in
  let small = Sibyl_trading.Propagator.predict_impact_bps t
    ~order_size_frac:0.01 ~time_horizon_s:10.0 in
  let large = Sibyl_trading.Propagator.predict_impact_bps t
    ~order_size_frac:0.10 ~time_horizon_s:10.0 in
  Alcotest.(check bool) "larger order = more impact" true Float.(large > small)

let test_longer_less_impact () =
  let t = Sibyl_trading.Propagator.create () in
  let short_t = Sibyl_trading.Propagator.predict_impact_bps t
    ~order_size_frac:0.05 ~time_horizon_s:1.0 in
  let long_t = Sibyl_trading.Propagator.predict_impact_bps t
    ~order_size_frac:0.05 ~time_horizon_s:100.0 in
  Alcotest.(check bool) "longer time = less impact" true Float.(short_t > long_t)

let test_zero_size () =
  let t = Sibyl_trading.Propagator.create () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps t
    ~order_size_frac:0.0 ~time_horizon_s:10.0 in
  Alcotest.(check float_eps) "zero size = zero impact" 0.0 impact

let test_zero_time () =
  let t = Sibyl_trading.Propagator.create () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps t
    ~order_size_frac:0.05 ~time_horizon_s:0.0 in
  Alcotest.(check float_eps) "zero time = zero impact" 0.0 impact

let test_clamped_at_1000 () =
  (* eta=1000, delta=0.0 => impact = 1000 * 1.0 * t^(-0.5), with t=0.001 => 31622.
     Clamp to 1000 *)
  let config = { default with eta = 1000.0; delta = 0.0 } in
  let t = Sibyl_trading.Propagator.create ~config () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps t
    ~order_size_frac:0.5 ~time_horizon_s:0.001 in
  Alcotest.(check float_eps) "clamped" 1000.0 impact

let test_negative_size () =
  let t = Sibyl_trading.Propagator.create () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps t
    ~order_size_frac:(-0.05) ~time_horizon_s:10.0 in
  Alcotest.(check float_eps) "negative size = zero" 0.0 impact

(* ── Calibration tests ── *)

let test_add_observation () =
  let t = Sibyl_trading.Propagator.create () in
  let obs : Sibyl_trading.Propagator.observation =
    { impact_bps = 5.0; order_size_frac = 0.01; time_horizon_s = 10.0 }
  in
  Sibyl_trading.Propagator.add_observation t obs;
  Alcotest.(check int) "one observation" 1 (List.length t.observations);
  Alcotest.(check int) "fills_since" 1 t.fills_since_calibration

let test_no_calibrate_below_min () =
  let config = { default with min_calibration_fills = 5 } in
  let t = Sibyl_trading.Propagator.create ~config () in
  (* Add 4 observations, below min of 5 *)
  for _ = 1 to 4 do
    let obs : Sibyl_trading.Propagator.observation =
      { impact_bps = 5.0; order_size_frac = 0.01; time_horizon_s = 10.0 }
    in
    Sibyl_trading.Propagator.add_observation t obs
  done;
  Sibyl_trading.Propagator.calibrate t;
  Alcotest.(check bool) "not calibrated" false t.calibrated;
  Alcotest.(check (float 1e-10)) "eta unchanged" 1.0 t.config.eta

let test_calibrate_after_min () =
  (* Generate synthetic data from known model: eta=2.0, delta=0.6, gamma=0.4
     impact = 2.0 * v^0.6 * t^(-0.4) *)
  let config = { default with min_calibration_fills = 10; regularization = 1e-8 } in
  let t = Sibyl_trading.Propagator.create ~config () in
  let rng = Random.State.make [| 42 |] in
  for _ = 1 to 30 do
    let v = 0.001 +. Random.State.float rng 0.1 in
    let time = 1.0 +. Random.State.float rng 100.0 in
    let impact = 2.0 *. Float.( ** ) v 0.6 *. Float.( ** ) time (-0.4) in
    let obs : Sibyl_trading.Propagator.observation =
      { impact_bps = impact; order_size_frac = v; time_horizon_s = time }
    in
    Sibyl_trading.Propagator.add_observation t obs
  done;
  Sibyl_trading.Propagator.calibrate t;
  Alcotest.(check bool) "calibrated" true t.calibrated;
  (* Should recover approximately eta=2.0, delta=0.6, gamma=0.4 *)
  Alcotest.(check (float 0.1)) "eta ~2.0" 2.0 t.config.eta;
  Alcotest.(check (float 0.05)) "delta ~0.6" 0.6 t.config.delta;
  Alcotest.(check (float 0.05)) "gamma ~0.4" 0.4 t.config.gamma

let test_auto_recalibrate () =
  let config =
    { default with
      min_calibration_fills = 5
    ; recalibrate_interval = 10
    ; regularization = 1e-8
    }
  in
  let t = Sibyl_trading.Propagator.create ~config () in
  let rng = Random.State.make [| 99 |] in
  (* Add 10 observations to trigger auto-recalibration *)
  for _ = 1 to 10 do
    let v = 0.001 +. Random.State.float rng 0.1 in
    let time = 1.0 +. Random.State.float rng 100.0 in
    let impact = 3.0 *. Float.( ** ) v 0.5 *. Float.( ** ) time (-0.5) in
    let obs : Sibyl_trading.Propagator.observation =
      { impact_bps = impact; order_size_frac = v; time_horizon_s = time }
    in
    Sibyl_trading.Propagator.add_observation t obs
  done;
  (* Auto-calibration should have triggered at fill #10 *)
  Alcotest.(check bool) "auto-calibrated" true t.calibrated

let test_observations_preserved () =
  let t = Sibyl_trading.Propagator.create () in
  for i = 1 to 5 do
    let obs : Sibyl_trading.Propagator.observation =
      { impact_bps = Float.of_int i
      ; order_size_frac = 0.01 *. Float.of_int i
      ; time_horizon_s = 10.0
      }
    in
    Sibyl_trading.Propagator.add_observation t obs
  done;
  Alcotest.(check int) "5 observations" 5 (List.length t.observations);
  (* Most recent is first (reverse chronological) *)
  let first = List.hd_exn t.observations in
  Alcotest.(check (float 1e-10)) "most recent impact" 5.0 first.impact_bps

let test_negative_impact_observation () =
  (* Negative impact observations should be filtered by calibrate (uses abs) *)
  let config = { default with min_calibration_fills = 5; regularization = 1e-8 } in
  let t = Sibyl_trading.Propagator.create ~config () in
  let rng = Random.State.make [| 77 |] in
  for _ = 1 to 20 do
    let v = 0.001 +. Random.State.float rng 0.1 in
    let time = 1.0 +. Random.State.float rng 100.0 in
    let impact = -.(1.5 *. Float.( ** ) v 0.5 *. Float.( ** ) time (-0.5)) in
    let obs : Sibyl_trading.Propagator.observation =
      { impact_bps = impact; order_size_frac = v; time_horizon_s = time }
    in
    Sibyl_trading.Propagator.add_observation t obs
  done;
  Sibyl_trading.Propagator.calibrate t;
  (* Should still calibrate since we filter using abs(impact) *)
  Alcotest.(check bool) "calibrated with negative impacts" true t.calibrated

let test_identical_observations () =
  (* All identical observations would be rank-deficient without regularization.
     With ridge regularization it should still produce a result. *)
  let config = { default with min_calibration_fills = 5; regularization = 1e-4 } in
  let t = Sibyl_trading.Propagator.create ~config () in
  for _ = 1 to 20 do
    let obs : Sibyl_trading.Propagator.observation =
      { impact_bps = 5.0; order_size_frac = 0.01; time_horizon_s = 10.0 }
    in
    Sibyl_trading.Propagator.add_observation t obs
  done;
  Sibyl_trading.Propagator.calibrate t;
  (* Regularization should prevent singular matrix *)
  Alcotest.(check bool) "calibrated despite identical obs" true t.calibrated;
  (* eta should be finite and positive *)
  Alcotest.(check bool) "eta finite" true (Float.is_finite t.config.eta);
  Alcotest.(check bool) "eta positive" true Float.(t.config.eta > 0.0)

(* ── Persistence tests ── *)

let test_snapshot_restore () =
  let config = { default with eta = 3.5; delta = 0.8; gamma = 0.3 } in
  let t = Sibyl_trading.Propagator.create ~config () in
  t.calibrated <- true;
  t.fills_since_calibration <- 42;
  let snap = Sibyl_trading.Propagator.snapshot t in
  (* Create fresh and restore *)
  let t2 = Sibyl_trading.Propagator.create () in
  Sibyl_trading.Propagator.restore t2 snap;
  Alcotest.(check (float 1e-10)) "eta restored" 3.5 t2.config.eta;
  Alcotest.(check (float 1e-10)) "delta restored" 0.8 t2.config.delta;
  Alcotest.(check (float 1e-10)) "gamma restored" 0.3 t2.config.gamma;
  Alcotest.(check bool) "calibrated restored" true t2.calibrated;
  Alcotest.(check int) "fills restored" 42 t2.fills_since_calibration

let test_restore_empty () =
  let t = Sibyl_trading.Propagator.create () in
  (* Restore from empty/invalid JSON should be a no-op *)
  Sibyl_trading.Propagator.restore t (`List []);
  Alcotest.(check (float 1e-10)) "eta unchanged" 1.0 t.config.eta;
  Alcotest.(check bool) "still uncalibrated" false t.calibrated;
  (* Restore from partial JSON *)
  Sibyl_trading.Propagator.restore t (`Assoc ["eta", `Float 7.7]);
  Alcotest.(check (float 1e-10)) "eta updated" 7.7 t.config.eta;
  Alcotest.(check (float 1e-10)) "delta unchanged" 0.5 t.config.delta

(* ── Runner ── *)

let () =
  Alcotest.run
    "propagator"
    [ ( "config"
      , [ Alcotest.test_case "defaults" `Quick test_defaults
        ; Alcotest.test_case "create" `Quick test_create
        ; Alcotest.test_case "custom_config" `Quick test_custom_config
        ] )
    ; ( "prediction"
      , [ Alcotest.test_case "basic" `Quick test_basic_prediction
        ; Alcotest.test_case "larger_more_impact" `Quick test_larger_more_impact
        ; Alcotest.test_case "longer_less_impact" `Quick test_longer_less_impact
        ; Alcotest.test_case "zero_size" `Quick test_zero_size
        ; Alcotest.test_case "zero_time" `Quick test_zero_time
        ; Alcotest.test_case "clamped_at_1000" `Quick test_clamped_at_1000
        ; Alcotest.test_case "negative_size" `Quick test_negative_size
        ] )
    ; ( "calibration"
      , [ Alcotest.test_case "add_observation" `Quick test_add_observation
        ; Alcotest.test_case "no_calibrate_below_min" `Quick test_no_calibrate_below_min
        ; Alcotest.test_case "calibrate_after_min" `Quick test_calibrate_after_min
        ; Alcotest.test_case "auto_recalibrate" `Quick test_auto_recalibrate
        ; Alcotest.test_case "observations_preserved" `Quick test_observations_preserved
        ; Alcotest.test_case "negative_impact" `Quick test_negative_impact_observation
        ; Alcotest.test_case "identical_observations" `Quick test_identical_observations
        ] )
    ; ( "persistence"
      , [ Alcotest.test_case "snapshot_restore" `Quick test_snapshot_restore
        ; Alcotest.test_case "restore_empty" `Quick test_restore_empty
        ] )
    ]
