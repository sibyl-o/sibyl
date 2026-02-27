(** Tests for live feed metrics tracker. *)

open! Core

(* ── Test 1: Create — fill_rate starts at 0.0 ── *)

let test_create () =
  let t = Sibyl_trading.Feed_metrics.create () in
  Alcotest.(check (float 1e-9)) "fill_rate = 0.0" 0.0
    (Sibyl_trading.Feed_metrics.fill_rate t)

(* ── Test 2: Fill rate — 10 orders, 8 fills → 0.8 ── *)

let test_fill_rate () =
  let t = Sibyl_trading.Feed_metrics.create () in
  for i = 1 to 10 do
    Sibyl_trading.Feed_metrics.record_order t ~instrument:(sprintf "BTC-%d" i)
  done;
  for i = 1 to 8 do
    Sibyl_trading.Feed_metrics.record_fill t
      ~instrument:(sprintf "BTC-%d" i) ~latency_ms:(Float.of_int i)
  done;
  Alcotest.(check (float 1e-9)) "fill_rate = 0.8" 0.8
    (Sibyl_trading.Feed_metrics.fill_rate t)

(* ── Test 3: Fill rate with no orders → 0.0 ── *)

let test_fill_rate_no_orders () =
  let t = Sibyl_trading.Feed_metrics.create () in
  Alcotest.(check (float 1e-9)) "fill_rate = 0.0" 0.0
    (Sibyl_trading.Feed_metrics.fill_rate t)

(* ── Test 4: Latency p50 — 10 fills with latencies 1..10 → p50 ~5-6 ── *)

let test_latency_p50 () =
  let t = Sibyl_trading.Feed_metrics.create () in
  for i = 1 to 10 do
    Sibyl_trading.Feed_metrics.record_fill t
      ~instrument:"BTC" ~latency_ms:(Float.of_int i)
  done;
  let p50 = Option.value_exn (Sibyl_trading.Feed_metrics.latency_p50 t) in
  Alcotest.(check bool) "p50 >= 5.0" true Float.(p50 >= 5.0);
  Alcotest.(check bool) "p50 <= 6.0" true Float.(p50 <= 6.0)

(* ── Test 5: Latency p95 — 100 fills → p95 >= 90 ── *)

let test_latency_p95 () =
  let t = Sibyl_trading.Feed_metrics.create () in
  for i = 1 to 100 do
    Sibyl_trading.Feed_metrics.record_fill t
      ~instrument:"BTC" ~latency_ms:(Float.of_int i)
  done;
  let p95 = Option.value_exn (Sibyl_trading.Feed_metrics.latency_p95 t) in
  Alcotest.(check bool) "p95 >= 90" true Float.(p95 >= 90.0)

(* ── Test 6: Latency empty → None ── *)

let test_latency_empty () =
  let t = Sibyl_trading.Feed_metrics.create () in
  Alcotest.(check bool) "p50 = None" true
    (Option.is_none (Sibyl_trading.Feed_metrics.latency_p50 t));
  Alcotest.(check bool) "p95 = None" true
    (Option.is_none (Sibyl_trading.Feed_metrics.latency_p95 t));
  Alcotest.(check bool) "p99 = None" true
    (Option.is_none (Sibyl_trading.Feed_metrics.latency_p99 t))

(* ── Test 7: Messages per second — 100 messages → rate >= 0.0 ── *)

let test_messages_per_second () =
  let t = Sibyl_trading.Feed_metrics.create () in
  for _ = 1 to 100 do
    Sibyl_trading.Feed_metrics.record_message t
  done;
  let rate = Sibyl_trading.Feed_metrics.messages_per_second t in
  Alcotest.(check bool) "rate >= 0.0" true Float.(rate >= 0.0)

(* ── Test 8: Window eviction — window=5, 10 entries → only 5 in queue ── *)

let test_window_eviction () =
  let config : Sibyl_trading.Feed_metrics.config =
    { window = 5; report_interval = 50 }
  in
  let t = Sibyl_trading.Feed_metrics.create ~config () in
  for i = 1 to 10 do
    Sibyl_trading.Feed_metrics.record_fill t
      ~instrument:"BTC" ~latency_ms:(Float.of_int i)
  done;
  (* After eviction, only the last 5 entries (6..10) remain.
     p50 of [6;7;8;9;10] should be ~8. *)
  let p50 = Option.value_exn (Sibyl_trading.Feed_metrics.latency_p50 t) in
  Alcotest.(check bool) "p50 >= 6.0" true Float.(p50 >= 6.0);
  Alcotest.(check bool) "p50 <= 10.0" true Float.(p50 <= 10.0);
  (* Also verify the fill counter still counts all 10 *)
  Alcotest.(check (float 1e-9)) "all 10 fills counted" 10.0
    (Float.of_int (let snap = Sibyl_trading.Feed_metrics.snapshot t in
                   match snap with
                   | `Assoc fields ->
                     (match List.Assoc.find_exn fields ~equal:String.equal "fills" with
                      | `Int n -> n
                      | _ -> 0)
                   | _ -> 0))

(* ── Test 9: Snapshot has expected keys ── *)

let test_snapshot_keys () =
  let t = Sibyl_trading.Feed_metrics.create () in
  Sibyl_trading.Feed_metrics.record_order t ~instrument:"ETH";
  Sibyl_trading.Feed_metrics.record_fill t ~instrument:"ETH" ~latency_ms:5.0;
  let snap = Sibyl_trading.Feed_metrics.snapshot t in
  match snap with
  | `Assoc fields ->
    let keys = List.map fields ~f:fst in
    let has key = List.mem keys key ~equal:String.equal in
    Alcotest.(check bool) "has fill_rate" true (has "fill_rate");
    Alcotest.(check bool) "has latency_p50" true (has "latency_p50");
    Alcotest.(check bool) "has latency_p95" true (has "latency_p95");
    Alcotest.(check bool) "has latency_p99" true (has "latency_p99");
    Alcotest.(check bool) "has orders" true (has "orders");
    Alcotest.(check bool) "has fills" true (has "fills");
    Alcotest.(check bool) "has messages" true (has "messages");
    Alcotest.(check bool) "has msg_per_sec" true (has "msg_per_sec")
  | _ -> Alcotest.fail "snapshot is not an Assoc"

(* ── Test 10: Default config values ── *)

let test_default_config () =
  let cfg = Sibyl_trading.Feed_metrics.default_config in
  Alcotest.(check int) "window = 100" 100 cfg.window;
  Alcotest.(check int) "report_interval = 50" 50 cfg.report_interval

(* ── Test 11: Multiple instruments counted together ── *)

let test_multiple_instruments () =
  let t = Sibyl_trading.Feed_metrics.create () in
  Sibyl_trading.Feed_metrics.record_order t ~instrument:"BTC";
  Sibyl_trading.Feed_metrics.record_order t ~instrument:"ETH";
  Sibyl_trading.Feed_metrics.record_order t ~instrument:"SOL";
  Sibyl_trading.Feed_metrics.record_fill t ~instrument:"BTC" ~latency_ms:1.0;
  Sibyl_trading.Feed_metrics.record_fill t ~instrument:"ETH" ~latency_ms:2.0;
  (* 3 orders, 2 fills → fill_rate = 2/3 *)
  let rate = Sibyl_trading.Feed_metrics.fill_rate t in
  Alcotest.(check (float 1e-9)) "fill_rate = 2/3"
    (2.0 /. 3.0) rate

(* ── Test 12: Latency p99 — 100 fills → p99 >= 95 ── *)

let test_latency_p99 () =
  let t = Sibyl_trading.Feed_metrics.create () in
  for i = 1 to 100 do
    Sibyl_trading.Feed_metrics.record_fill t
      ~instrument:"BTC" ~latency_ms:(Float.of_int i)
  done;
  let p99 = Option.value_exn (Sibyl_trading.Feed_metrics.latency_p99 t) in
  Alcotest.(check bool) "p99 >= 95" true Float.(p99 >= 95.0)

(* ── Runner ── *)

let () =
  Alcotest.run
    "feed_metrics"
    [ ( "basic"
      , [ Alcotest.test_case "create" `Quick test_create
        ; Alcotest.test_case "fill_rate" `Quick test_fill_rate
        ; Alcotest.test_case "fill_rate_no_orders" `Quick test_fill_rate_no_orders
        ; Alcotest.test_case "default_config" `Quick test_default_config
        ; Alcotest.test_case "multiple_instruments" `Quick test_multiple_instruments
        ] )
    ; ( "latency"
      , [ Alcotest.test_case "latency_p50" `Quick test_latency_p50
        ; Alcotest.test_case "latency_p95" `Quick test_latency_p95
        ; Alcotest.test_case "latency_p99" `Quick test_latency_p99
        ; Alcotest.test_case "latency_empty" `Quick test_latency_empty
        ; Alcotest.test_case "window_eviction" `Quick test_window_eviction
        ] )
    ; ( "throughput"
      , [ Alcotest.test_case "messages_per_second" `Quick test_messages_per_second
        ; Alcotest.test_case "snapshot_keys" `Quick test_snapshot_keys
        ] )
    ]
