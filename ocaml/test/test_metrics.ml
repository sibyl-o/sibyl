(** Tests for Sibyl_monitoring.Metrics — histograms, counters, snapshot. *)

open! Core

(* ── Helpers ─────────────────────────────────── *)

let float_tol = Alcotest.float 0.001

(* ── 1. Fresh metrics: all zeros ──────────────── *)

let test_create_empty () =
  let m = Sibyl_monitoring.Metrics.create () in
  Alcotest.(check int) "total_cycles" 0 m.total_cycles.value;
  Alcotest.(check int) "fill_count" 0 m.fill_count.value;
  Alcotest.(check int) "partial_fill_count" 0 m.partial_fill_count.value;
  Alcotest.(check int) "cancel_count" 0 m.cancel_count.value;
  Alcotest.(check int) "error_count" 0 m.error_count.value

(* ── 2. record_cycle increments ───────────────── *)

let test_record_cycle () =
  let m = Sibyl_monitoring.Metrics.create () in
  Sibyl_monitoring.Metrics.record_cycle m ~duration_ms:1.5 ~signals:3;
  Alcotest.(check int) "total_cycles" 1 m.total_cycles.value;
  Alcotest.(check int) "histogram count" 1
    (Sibyl_monitoring.Metrics.histogram_count m.cycle_time_ms)

(* ── 3. Multiple cycles → correct percentiles ─── *)

let test_multiple_cycles () =
  let m = Sibyl_monitoring.Metrics.create () in
  (* Record durations 1.0 through 10.0 *)
  for i = 1 to 10 do
    Sibyl_monitoring.Metrics.record_cycle m
      ~duration_ms:(Float.of_int i) ~signals:0
  done;
  Alcotest.(check int) "total_cycles" 10 m.total_cycles.value;
  let p50 = Sibyl_monitoring.Metrics.percentile m.cycle_time_ms 0.50 in
  (* p50 of [1..10] ≈ 5 *)
  Alcotest.(check bool) "p50 in range" true Float.(p50 >= 4.0 && p50 <= 6.0)

(* ── 4. record_risk_block ─────────────────────── *)

let test_risk_block () =
  let m = Sibyl_monitoring.Metrics.create () in
  Sibyl_monitoring.Metrics.record_risk_block m ~layer:"vpin";
  Sibyl_monitoring.Metrics.record_risk_block m ~layer:"vpin";
  Sibyl_monitoring.Metrics.record_risk_block m ~layer:"liquidity";
  let vpin_count =
    match Hashtbl.find m.risk_blocks "vpin" with
    | Some c -> c.value
    | None -> 0
  in
  let liq_count =
    match Hashtbl.find m.risk_blocks "liquidity" with
    | Some c -> c.value
    | None -> 0
  in
  Alcotest.(check int) "vpin blocks" 2 vpin_count;
  Alcotest.(check int) "liquidity blocks" 1 liq_count

(* ── 5. Different layers tracked independently ── *)

let test_risk_multiple_layers () =
  let m = Sibyl_monitoring.Metrics.create () in
  Sibyl_monitoring.Metrics.record_risk_block m ~layer:"kill_switch";
  Sibyl_monitoring.Metrics.record_risk_block m ~layer:"cvar";
  Sibyl_monitoring.Metrics.record_risk_block m ~layer:"cvar";
  Sibyl_monitoring.Metrics.record_risk_block m ~layer:"cvar";
  let ks = match Hashtbl.find m.risk_blocks "kill_switch" with
    | Some c -> c.value | None -> 0 in
  let cv = match Hashtbl.find m.risk_blocks "cvar" with
    | Some c -> c.value | None -> 0 in
  Alcotest.(check int) "kill_switch" 1 ks;
  Alcotest.(check int) "cvar" 3 cv

(* ── 6. record_fill + partial ─────────────────── *)

let test_record_fill () =
  let m = Sibyl_monitoring.Metrics.create () in
  Sibyl_monitoring.Metrics.record_fill m ~partial:false;
  Sibyl_monitoring.Metrics.record_fill m ~partial:true;
  Sibyl_monitoring.Metrics.record_fill m ~partial:false;
  Alcotest.(check int) "total fills" 3 m.fill_count.value;
  Alcotest.(check int) "partial fills" 1 m.partial_fill_count.value

(* ── 7. record_cancel ─────────────────────────── *)

let test_record_cancel () =
  let m = Sibyl_monitoring.Metrics.create () in
  Sibyl_monitoring.Metrics.record_cancel m;
  Sibyl_monitoring.Metrics.record_cancel m;
  Alcotest.(check int) "cancels" 2 m.cancel_count.value

(* ── 8. record_error ──────────────────────────── *)

let test_record_error () =
  let m = Sibyl_monitoring.Metrics.create () in
  Sibyl_monitoring.Metrics.record_error m;
  Alcotest.(check int) "errors" 1 m.error_count.value

(* ── 9. percentile of known sequence ──────────── *)

let test_percentile_sorted () =
  let h = Sibyl_monitoring.Metrics.create_histogram ~capacity:10 () in
  List.iter [ 1.0; 2.0; 3.0; 4.0; 5.0 ] ~f:(fun v ->
    Sibyl_monitoring.Metrics.record_value h v);
  let p50 = Sibyl_monitoring.Metrics.percentile h 0.50 in
  Alcotest.(check float_tol) "p50 of [1..5]" 3.0 p50

(* ── 10. percentile of empty → 0.0 ──────────── *)

let test_percentile_empty () =
  let h = Sibyl_monitoring.Metrics.create_histogram () in
  let p50 = Sibyl_monitoring.Metrics.percentile h 0.50 in
  Alcotest.(check float_tol) "empty p50" 0.0 p50

(* ── 11. snapshot JSON structure ─────────────── *)

let test_snapshot_structure () =
  let m = Sibyl_monitoring.Metrics.create () in
  Sibyl_monitoring.Metrics.record_cycle m ~duration_ms:2.0 ~signals:1;
  Sibyl_monitoring.Metrics.record_fill m ~partial:false;
  let json = Sibyl_monitoring.Metrics.snapshot m in
  match json with
  | `Assoc fields ->
    let has key = List.Assoc.mem fields ~equal:String.equal key in
    Alcotest.(check bool) "has cycle_time_ms" true (has "cycle_time_ms");
    Alcotest.(check bool) "has signals_per_cycle" true (has "signals_per_cycle");
    Alcotest.(check bool) "has risk_blocks" true (has "risk_blocks");
    Alcotest.(check bool) "has fills" true (has "fills");
    Alcotest.(check bool) "has cancels" true (has "cancels");
    Alcotest.(check bool) "has errors" true (has "errors");
    Alcotest.(check bool) "has total_cycles" true (has "total_cycles");
    Alcotest.(check bool) "has uptime_s" true (has "uptime_s")
  | _ -> Alcotest.fail "expected Assoc"

(* ── 12. Window eviction ─────────────────────── *)

let test_window_eviction () =
  let h = Sibyl_monitoring.Metrics.create_histogram ~capacity:3 () in
  Sibyl_monitoring.Metrics.record_value h 10.0;
  Sibyl_monitoring.Metrics.record_value h 20.0;
  Sibyl_monitoring.Metrics.record_value h 30.0;
  Alcotest.(check int) "at capacity" 3
    (Sibyl_monitoring.Metrics.histogram_count h);
  (* Adding 4th evicts oldest (10.0) *)
  Sibyl_monitoring.Metrics.record_value h 40.0;
  Alcotest.(check int) "still 3" 3
    (Sibyl_monitoring.Metrics.histogram_count h);
  (* Mean should be (20 + 30 + 40) / 3 = 30 *)
  let mean = Sibyl_monitoring.Metrics.histogram_mean h in
  Alcotest.(check float_tol) "mean after eviction" 30.0 mean

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "metrics"
    [ ( "create"
      , [ Alcotest.test_case "empty" `Quick test_create_empty ] )
    ; ( "cycle"
      , [ Alcotest.test_case "single" `Quick test_record_cycle
        ; Alcotest.test_case "multiple" `Quick test_multiple_cycles
        ] )
    ; ( "risk"
      , [ Alcotest.test_case "block" `Quick test_risk_block
        ; Alcotest.test_case "multi_layer" `Quick test_risk_multiple_layers
        ] )
    ; ( "fills"
      , [ Alcotest.test_case "fill_partial" `Quick test_record_fill
        ; Alcotest.test_case "cancel" `Quick test_record_cancel
        ; Alcotest.test_case "error" `Quick test_record_error
        ] )
    ; ( "percentile"
      , [ Alcotest.test_case "sorted" `Quick test_percentile_sorted
        ; Alcotest.test_case "empty" `Quick test_percentile_empty
        ] )
    ; ( "snapshot"
      , [ Alcotest.test_case "structure" `Quick test_snapshot_structure ] )
    ; ( "window"
      , [ Alcotest.test_case "eviction" `Quick test_window_eviction ] )
    ]
