(** Tests for vol_regime and vol_arb IPC export (OCaml writes → Python reads). *)

open! Core

(* ── Helpers ─────────────────────────────────── *)

let tmp_base () =
  (* See test_ipc_bridge.ml — mkdtemp eliminates /tmp collision flake. *)
  Core_unix.mkdtemp "/tmp/sibyl_dx_test_vol_"

let make_bridge () =
  let base_dir = tmp_base () in
  Sibyl_ipc.Bridge.create ~base_dir ()

let now_iso () =
  let now = Time_float.now () in
  Time_float.to_string_iso8601_basic now ~zone:Time_float.Zone.utc

(* ── Test 1: write/read vol_regime roundtrip ─── *)

let test_write_read_vol_regime () =
  let bridge = make_bridge () in
  let msg : Sibyl_ipc.Message.vol_regime_ipc =
    { vol_regime = "high"
    ; vol_percentile = 0.85
    ; updated_at = now_iso ()
    ; correlation_id = None
    }
  in
  (match Sibyl_ipc.Bridge.write_vol_regime bridge msg with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_vol_regime bridge with
  | Ok (Some loaded) ->
    Alcotest.(check string) "regime" "high" loaded.vol_regime;
    Alcotest.(check (float 0.001)) "percentile" 0.85 loaded.vol_percentile
  | Ok None -> Alcotest.fail "expected Some"
  | Error e -> Alcotest.fail e

(* ── Test 2: vol_regime missing → None ────────── *)

let test_vol_regime_missing () =
  let bridge = make_bridge () in
  match Sibyl_ipc.Bridge.read_vol_regime bridge with
  | Ok None -> ()
  | Ok (Some _) -> Alcotest.fail "expected None"
  | Error e -> Alcotest.fail e

(* ── Test 3: vol_regime corrupt → Error ────────── *)

let test_vol_regime_corrupt () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "vol_regime.json" in
  Out_channel.write_all path ~data:"{ not valid json !!!";
  match Sibyl_ipc.Bridge.read_vol_regime bridge with
  | Error _ -> ()
  | Ok _ -> Alcotest.fail "should be Error for corrupt JSON"

(* ── Test 4: vol_regime atomic (no .tmp left) ── *)

let test_vol_regime_atomic () =
  let bridge = make_bridge () in
  let msg : Sibyl_ipc.Message.vol_regime_ipc =
    { vol_regime = "low"; vol_percentile = 0.15; updated_at = now_iso (); correlation_id = None }
  in
  (match Sibyl_ipc.Bridge.write_vol_regime bridge msg with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  let tmp_path = bridge.base_dir ^/ "vol_regime.json.tmp" in
  Alcotest.(check bool) "no tmp file" false (Sys_unix.file_exists_exn tmp_path)

(* ── Test 5: write/read vol_arb roundtrip ─────── *)

let test_write_read_vol_arb () =
  let bridge = make_bridge () in
  let msg : Sibyl_ipc.Message.vol_arb_ipc =
    { mean_zscore = 1.42
    ; net_skew = -0.35
    ; n_expiries = 4
    ; updated_at = now_iso ()
    }
  in
  (match Sibyl_ipc.Bridge.write_vol_arb bridge msg with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_vol_arb bridge with
  | Ok (Some loaded) ->
    Alcotest.(check (float 0.001)) "mean_zscore" 1.42 loaded.mean_zscore;
    Alcotest.(check (float 0.001)) "net_skew" (-0.35) loaded.net_skew;
    Alcotest.(check int) "n_expiries" 4 loaded.n_expiries
  | Ok None -> Alcotest.fail "expected Some"
  | Error e -> Alcotest.fail e

(* ── Test 6: vol_arb missing → None ──────────── *)

let test_vol_arb_missing () =
  let bridge = make_bridge () in
  match Sibyl_ipc.Bridge.read_vol_arb bridge with
  | Ok None -> ()
  | Ok (Some _) -> Alcotest.fail "expected None"
  | Error e -> Alcotest.fail e

(* ── Test 7: vol_arb corrupt → Error ──────────── *)

let test_vol_arb_corrupt () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "vol_arb_status.json" in
  Out_channel.write_all path ~data:"{ not valid json !!!";
  match Sibyl_ipc.Bridge.read_vol_arb bridge with
  | Error _ -> ()
  | Ok _ -> Alcotest.fail "should be Error for corrupt JSON"

(* ── Test 8: check_files shows vol files ─────── *)

let test_check_files_vol_present () =
  let bridge = make_bridge () in
  let vr : Sibyl_ipc.Message.vol_regime_ipc =
    { vol_regime = "medium"; vol_percentile = 0.5; updated_at = now_iso (); correlation_id = None }
  in
  let va : Sibyl_ipc.Message.vol_arb_ipc =
    { mean_zscore = 0.9; net_skew = 0.1; n_expiries = 2; updated_at = now_iso () }
  in
  (match Sibyl_ipc.Bridge.write_vol_regime bridge vr with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  (match Sibyl_ipc.Bridge.write_vol_arb bridge va with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  let status = Sibyl_ipc.Bridge.check_files bridge in
  Alcotest.(check bool) "vol_regime present" true status.vol_regime_present;
  Alcotest.(check bool) "vol_arb present" true status.vol_arb_present

(* ── Test 9: vol_regime overwrite (last writer wins) *)

let test_vol_regime_overwrite () =
  let bridge = make_bridge () in
  let msg1 : Sibyl_ipc.Message.vol_regime_ipc =
    { vol_regime = "low"; vol_percentile = 0.10; updated_at = now_iso (); correlation_id = None }
  in
  let msg2 : Sibyl_ipc.Message.vol_regime_ipc =
    { vol_regime = "high"; vol_percentile = 0.90; updated_at = now_iso (); correlation_id = None }
  in
  (match Sibyl_ipc.Bridge.write_vol_regime bridge msg1 with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  (match Sibyl_ipc.Bridge.write_vol_regime bridge msg2 with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_vol_regime bridge with
  | Ok (Some loaded) ->
    Alcotest.(check string) "second write wins" "high" loaded.vol_regime;
    Alcotest.(check (float 0.001)) "percentile" 0.90 loaded.vol_percentile
  | Ok None -> Alcotest.fail "expected Some"
  | Error e -> Alcotest.fail e

(* ── Test 10: vol_arb_status from strategy → None (no surface) *)

let test_vol_arb_strategy_no_surface () =
  let open Sibyl_contract.Instrument in
  let config : Sibyl_trading.Vol_arb.config =
    { entry_z = 1.5
    ; exit_z = 0.5
    ; max_lots = 10
    ; refit_ticks = 5
    ; instrument = Future { underlying = "BTC"; expiry = Perpetual
                          ; multiplier = 1; tick_size_cents = 1
                          ; exchange = Deribit }
    ; rate = 0.05
    ; surface_model = SVI
    }
  in
  let strategy = Sibyl_trading.Vol_arb.create_strategy ~config ~spot_price:95000.0 in
  match strategy.get_vol_arb_status with
  | None -> Alcotest.fail "vol_arb should have Some accessor"
  | Some get_status ->
    (* No ticks processed → no surface → None *)
    match get_status () with
    | None -> ()
    | Some _ -> Alcotest.fail "expected None when no surface fitted"

(* ── Test 11: write/read metrics_ipc roundtrip ── *)

let test_write_read_metrics () =
  let bridge = make_bridge () in
  let msg : Sibyl_ipc.Message.metrics_ipc =
    { metrics_json = {|{"total_cycles":42,"uptime_s":100.5}|}
    ; updated_at = now_iso ()
    }
  in
  (match Sibyl_ipc.Bridge.write_metrics bridge msg with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_metrics bridge with
  | Ok (Some loaded) ->
    Alcotest.(check string) "metrics_json"
      {|{"total_cycles":42,"uptime_s":100.5}|} loaded.metrics_json
  | Ok None -> Alcotest.fail "expected Some"
  | Error e -> Alcotest.fail e

(* ── Test 12: check_files shows metrics ────────── *)

let test_check_files_metrics_present () =
  let bridge = make_bridge () in
  let status_before = Sibyl_ipc.Bridge.check_files bridge in
  Alcotest.(check bool) "metrics absent" false status_before.metrics_present;
  let msg : Sibyl_ipc.Message.metrics_ipc =
    { metrics_json = {|{}|}; updated_at = now_iso () }
  in
  (match Sibyl_ipc.Bridge.write_metrics bridge msg with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  let status_after = Sibyl_ipc.Bridge.check_files bridge in
  Alcotest.(check bool) "metrics present" true status_after.metrics_present

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "ipc_vol_export"
    [ ( "vol_regime"
      , [ Alcotest.test_case "write_read" `Quick test_write_read_vol_regime
        ; Alcotest.test_case "missing" `Quick test_vol_regime_missing
        ; Alcotest.test_case "corrupt" `Quick test_vol_regime_corrupt
        ; Alcotest.test_case "atomic" `Quick test_vol_regime_atomic
        ; Alcotest.test_case "overwrite" `Quick test_vol_regime_overwrite
        ] )
    ; ( "vol_arb"
      , [ Alcotest.test_case "write_read" `Quick test_write_read_vol_arb
        ; Alcotest.test_case "missing" `Quick test_vol_arb_missing
        ; Alcotest.test_case "corrupt" `Quick test_vol_arb_corrupt
        ] )
    ; ( "check_files"
      , [ Alcotest.test_case "vol_present" `Quick test_check_files_vol_present ] )
    ; ( "metrics"
      , [ Alcotest.test_case "write_read" `Quick test_write_read_metrics
        ; Alcotest.test_case "check_files" `Quick test_check_files_metrics_present
        ] )
    ; ( "strategy"
      , [ Alcotest.test_case "no_surface" `Quick test_vol_arb_strategy_no_surface ] )
    ]
