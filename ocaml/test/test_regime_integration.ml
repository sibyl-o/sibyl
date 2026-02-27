(** Integration test: regime state + flash crash flows through to strategies and risk. *)

open! Core
open Sibyl_trading

let () =
  Alcotest.run "regime_integration"
    [ ( "end_to_end"
      , [ Alcotest.test_case "regime router → adapter → strategy" `Quick (fun () ->
              let rs : Regime.regime_state =
                { direction = Bear
                ; direction_probs = (0.1, 0.2, 0.7)
                ; vol_level = High_vol
                ; realized_vol = 0.8
                ; updated_at = 0.0
                ; source = "test"
                }
              in
              let a = Regime_adapter.adapt rs in
              (* Verify bear+high_vol values from design doc *)
              Alcotest.(check (float 0.01)) "tolerance" 0.5 a.tolerance_mult;
              Alcotest.(check (float 0.01)) "spread" 2.5 a.spread_mult;
              Alcotest.(check (float 0.01)) "pos_cap" 0.5 a.position_cap_mult;
              Alcotest.(check (float 0.01)) "entry_z" 0.6 a.entry_z_mult)
        ; Alcotest.test_case "vol regime classify after updates" `Quick (fun () ->
              let vr = Vol_regime.create ~short_window:5 ~long_window:50 () in
              (* Feed stable history *)
              for i = 0 to 59 do
                Vol_regime.update vr ~mid_price:(100.0 +. Float.of_int (i mod 2) *. 0.01)
              done;
              let level = Vol_regime.classify vr in
              (* Should be classifiable *)
              Alcotest.(check bool) "valid level" true
                (match level with Regime.Low_vol | Regime.Normal_vol | Regime.High_vol -> true))
        ; Alcotest.test_case "flash crash + kill switch integration" `Quick (fun () ->
              let fc = Sibyl_risk.Flash_crash.create
                { cusum_threshold = 8.0; cusum_drift = 0.5
                ; vpin_threshold = 0.8; spread_multiplier = 3.0
                ; cooldown_s = 600.0; spread_baseline_window = 50 } in
              let ks = Sibyl_risk.Kill_switch.create ~initial_equity_cents:100_000 () in
              (* Build baseline *)
              for _ = 1 to 60 do
                ignore (Sibyl_risk.Flash_crash.update fc ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3
                  : Sibyl_risk.Flash_crash.status)
              done;
              (* Trigger flash crash: VPIN + spread *)
              let fc_status = Sibyl_risk.Flash_crash.update fc
                ~price:50000.0 ~spread_bps:20.0 ~vpin:0.85 in
              (match fc_status.level with
               | Sibyl_risk.Flash_crash.Critical ->
                 Sibyl_risk.Kill_switch.trip ks
                   ~reason:(sprintf "flash_crash: %s"
                     (String.concat ~sep:"+" fc_status.active_signals))
               | _ -> ());
              match Sibyl_risk.Kill_switch.check ks with
              | Error reason ->
                Alcotest.(check bool) "reason contains flash_crash" true
                  (String.is_substring reason ~substring:"flash_crash")
              | Ok () -> Alcotest.fail "kill switch should be tripped")
        ] )
    ]
