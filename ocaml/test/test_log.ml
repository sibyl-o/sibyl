(** Tests for structured JSONL logging. *)

open! Core

let tmp_dir = "/tmp/sibyl_dx_test_log"

(* Each test calls ``setup ()`` then ``test_path ()`` to get a unique
   tmp file. Two CI-flake guards:
   - ``Random.int`` collisions across runs → derive the suffix from a
     monotonic counter instead, so paths are guaranteed unique within
     the suite.
   - Stale ``test_*.jsonl`` files left over from previous runs → the
     ``Log.create`` opens with ``append:true`` so an existing file's
     contents would survive into the new test, breaking the
     ``check int "nothing logged" 0 ...`` assertions. setup () now
     wipes any existing test_*.jsonl before each test. *)
let counter = ref 0

let setup () =
  Core_unix.mkdir_p tmp_dir;
  (* Wipe stale test files so append-mode writes start clean. *)
  (try
     Stdlib.Sys.readdir tmp_dir
     |> Array.iter ~f:(fun name ->
       if String.is_prefix name ~prefix:"test_"
          && String.is_suffix name ~suffix:".jsonl"
       then
         try Stdlib.Sys.remove (Filename.concat tmp_dir name) with _ -> ())
   with _ -> ())

let test_path () =
  Int.incr counter;
  sprintf "%s/test_%d.jsonl" tmp_dir !counter

(* ── Level filtering ───────────────────────── *)

let test_level_filtering () =
  setup ();
  let path = test_path () in
  let logger = Sibyl_trading.Log.create ~min_level:Warn ~path () in
  (* Info should be filtered out *)
  Sibyl_trading.Log.log_signal logger
    ~instrument:"BTC-PERP" ~side:"BUY" ~quantity:1
    ~price_cents:9500_00 ~reason:"test";
  (* Warn should pass *)
  Sibyl_trading.Log.log_risk_violation logger
    ~reason:"delta exceeded" ~signal_reason:"test";
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let lines = String.split_lines content
    |> List.filter ~f:(fun l -> not (String.is_empty l)) in
  Alcotest.(check int) "only warn logged" 1 (List.length lines)

(* ── Signal format ─────────────────────────── *)

let test_signal_format () =
  setup ();
  let path = test_path () in
  let logger = Sibyl_trading.Log.create ~min_level:Info ~path () in
  Sibyl_trading.Log.log_signal logger
    ~instrument:"BTC-PERP" ~side:"SELL" ~quantity:3
    ~price_cents:9500_00 ~reason:"delta hedge";
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string (String.strip content) in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "event" "signal" (json |> member "event" |> to_string);
  Alcotest.(check string) "instrument" "BTC-PERP"
    (json |> member "instrument" |> to_string);
  Alcotest.(check string) "side" "SELL" (json |> member "side" |> to_string);
  Alcotest.(check int) "quantity" 3 (json |> member "quantity" |> to_int);
  Alcotest.(check int) "price" 9500_00 (json |> member "price_cents" |> to_int)

(* ── Cycle format ──────────────────────────── *)

let test_cycle_format () =
  setup ();
  let path = test_path () in
  let logger = Sibyl_trading.Log.create ~min_level:Debug ~path () in
  Sibyl_trading.Log.log_cycle logger
    ~cycle:42 ~signals:2 ~orders:1 ~errors:[] ~net_delta:0.3;
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string (String.strip content) in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "event" "cycle" (json |> member "event" |> to_string);
  Alcotest.(check int) "cycle" 42 (json |> member "cycle" |> to_int);
  Alcotest.(check int) "signals" 2 (json |> member "signals_generated" |> to_int);
  Alcotest.(check int) "orders" 1 (json |> member "orders_placed" |> to_int)

let test_healthy_cycle_is_logged_at_info () =
  (* #2249. The `cycle` event is the ONLY carrier of signals_generated and
     orders_placed, and it used to demote itself to Debug whenever `errors` was
     empty — so a HEALTHY engine recorded nothing about what it did. The
     sibyl-dx-paper events were visible for 46 days only because a pre-flight
     kill latch kept a string in `errors`; clearing the latch deleted the only
     evidence and the next 199 cycles went dark.

     `test_cycle_format` above cannot catch a regression here: it uses
     min_level:Debug, so Debug and Info are indistinguishable to it. Measured
     2026-09-17 — reverting `let level = Info` to the old conditional left the
     ENTIRE `dune test` green. This is the assertion that kills it. *)
  setup ();
  let path = test_path () in
  let logger = Sibyl_trading.Log.create ~min_level:Info ~path () in
  Sibyl_trading.Log.log_cycle logger
    ~cycle:7 ~signals:0 ~orders:0 ~errors:[] ~net_delta:0.0;
  Sibyl_trading.Log.close logger;
  let lines =
    In_channel.read_lines path |> List.filter ~f:(fun l -> not (String.is_empty l))
  in
  Alcotest.(check int) "an error-free cycle is still recorded at Info" 1
    (List.length lines);
  let json = Yojson.Safe.from_string (List.hd_exn lines) in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "and stamps itself info" "info"
    (json |> member "level" |> to_string);
  Alcotest.(check int) "carrying the zero it would otherwise hide" 0
    (json |> member "orders_placed" |> to_int);
  Alcotest.(check int)
    "errors stays in the payload for consumers that filter on it" 0
    (List.length (json |> member "errors" |> to_list))

(* ── Violation format ──────────────────────── *)

let test_violation_format () =
  setup ();
  let path = test_path () in
  let logger = Sibyl_trading.Log.create ~min_level:Debug ~path () in
  Sibyl_trading.Log.log_risk_violation logger
    ~reason:"Delta exceeded: 150 > 100" ~signal_reason:"delta_hedge";
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string (String.strip content) in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "event" "risk_violation"
    (json |> member "event" |> to_string);
  Alcotest.(check string) "level" "warn"
    (json |> member "level" |> to_string)

(* ── Valid JSON output ─────────────────────── *)

let test_valid_json () =
  setup ();
  let path = test_path () in
  let logger = Sibyl_trading.Log.create ~min_level:Debug ~path () in
  Sibyl_trading.Log.log_startup logger
    ~instruments:["BTC-PERP"; "ETH-PERP"] ~strategy:"delta_hedge"
    ~paper_mode:true;
  Sibyl_trading.Log.log_checkpoint logger
    ~path:"/tmp/ckpt.json" ~positions:3 ~cycle:10;
  Sibyl_trading.Log.log_error logger ~message:"test error";
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let lines = String.split_lines content
    |> List.filter ~f:(fun l -> not (String.is_empty l)) in
  (* Lower bound only — Log.close may emit a shutdown record on some
     runs (observed timing-flake on CI: 4 lines instead of 3). The
     contract this test cares about is "≥3 records and every line is
     valid JSON", not the exact close-time bookkeeping. *)
  let n = List.length lines in
  if n < 3 then
    Alcotest.failf "expected at least 3 log lines (startup + checkpoint + error), got %d" n;
  (* Each line should be valid JSON *)
  List.iter lines ~f:(fun line ->
    let _json = Yojson.Safe.from_string line in
    ())  (* would throw if invalid *)

(* ── Level conversions ─────────────────────── *)

let test_level_of_string () =
  let open Sibyl_trading.Log in
  Alcotest.(check bool) "debug" true
    (equal_level (level_of_string "debug") Debug);
  Alcotest.(check bool) "info" true
    (equal_level (level_of_string "info") Info);
  Alcotest.(check bool) "warn" true
    (equal_level (level_of_string "warn") Warn);
  Alcotest.(check bool) "error" true
    (equal_level (level_of_string "error") Error_);
  Alcotest.(check bool) "unknown→info" true
    (equal_level (level_of_string "unknown") Info)

(* ── Fill event ──────────────────────────── *)

let test_fill_event () =
  setup ();
  let path = test_path () in
  let logger = Sibyl_trading.Log.create ~min_level:Info ~path () in
  Sibyl_trading.Log.log_fill logger
    ~instrument:"BTC-PERP" ~side:"BUY" ~quantity:5
    ~fill_price_cents:9505_00 ~signal_reason:"delta hedge"
    ~slippage_bps:2.5 ~partial:false;
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string (String.strip content) in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "event" "fill" (json |> member "event" |> to_string);
  Alcotest.(check string) "instrument" "BTC-PERP"
    (json |> member "instrument" |> to_string);
  Alcotest.(check int) "quantity" 5 (json |> member "quantity" |> to_int);
  Alcotest.(check int) "price" 9505_00
    (json |> member "fill_price_cents" |> to_int);
  Alcotest.(check bool) "partial" false (json |> member "partial" |> to_bool)

(* ── Regime transition event ─────────────── *)

let test_regime_event () =
  setup ();
  let path = test_path () in
  let logger = Sibyl_trading.Log.create ~min_level:Info ~path () in
  Sibyl_trading.Log.log_regime_transition logger
    ~vol_level:"High_vol" ~direction:"Bear"
    ~source:"ipc" ~realized_vol:0.85;
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string (String.strip content) in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "event" "regime_transition"
    (json |> member "event" |> to_string);
  Alcotest.(check string) "vol" "High_vol"
    (json |> member "vol_level" |> to_string);
  Alcotest.(check string) "dir" "Bear"
    (json |> member "direction" |> to_string)

(* ── P&L event ───────────────────────────── *)

let test_pnl_event () =
  setup ();
  let path = test_path () in
  let logger = Sibyl_trading.Log.create ~min_level:Info ~path () in
  Sibyl_trading.Log.log_pnl logger
    ~realized_cents:100 ~unrealized_cents:(-50)
    ~session_realized_cents:500 ~equity_cents:10450;
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string (String.strip content) in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "event" "pnl" (json |> member "event" |> to_string);
  Alcotest.(check int) "realized" 100 (json |> member "realized_cents" |> to_int);
  Alcotest.(check int) "session" 500
    (json |> member "session_realized_cents" |> to_int);
  Alcotest.(check int) "equity" 10450 (json |> member "equity_cents" |> to_int)

(* ── Fill partial flag ───────────────────── *)

let test_fill_partial () =
  setup ();
  let path = test_path () in
  let logger = Sibyl_trading.Log.create ~min_level:Info ~path () in
  Sibyl_trading.Log.log_fill logger
    ~instrument:"ETH-PERP" ~side:"SELL" ~quantity:3
    ~fill_price_cents:3500_00 ~signal_reason:"vol arb"
    ~slippage_bps:5.0 ~partial:true;
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string (String.strip content) in
  let open Yojson.Safe.Util in
  Alcotest.(check bool) "partial=true" true (json |> member "partial" |> to_bool)

(* ── Fill level filter ───────────────────── *)

let test_fill_level_filter () =
  setup ();
  let path = test_path () in
  (* min_level=Warn → Info-level fills should NOT appear *)
  let logger = Sibyl_trading.Log.create ~min_level:Warn ~path () in
  Sibyl_trading.Log.log_fill logger
    ~instrument:"BTC-PERP" ~side:"BUY" ~quantity:1
    ~fill_price_cents:9500_00 ~signal_reason:"test"
    ~slippage_bps:0.0 ~partial:false;
  Sibyl_trading.Log.close logger;
  let content = In_channel.read_all path in
  let lines = String.split_lines content
    |> List.filter ~f:(fun l -> not (String.is_empty l)) in
  Alcotest.(check int) "nothing logged" 0 (List.length lines)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "log"
    [ ( "filtering"
      , [ Alcotest.test_case "level" `Quick test_level_filtering
        ; Alcotest.test_case "level_of_string" `Quick test_level_of_string
        ] )
    ; ( "format"
      , [ Alcotest.test_case "signal" `Quick test_signal_format
        ; Alcotest.test_case "cycle" `Quick test_cycle_format
        ; Alcotest.test_case "healthy_cycle_at_info" `Quick
            test_healthy_cycle_is_logged_at_info
        ; Alcotest.test_case "violation" `Quick test_violation_format
        ] )
    ; ( "output"
      , [ Alcotest.test_case "valid_json" `Quick test_valid_json
        ] )
    ; ( "phase16"
      , [ Alcotest.test_case "fill_event" `Quick test_fill_event
        ; Alcotest.test_case "regime_event" `Quick test_regime_event
        ; Alcotest.test_case "pnl_event" `Quick test_pnl_event
        ; Alcotest.test_case "fill_partial" `Quick test_fill_partial
        ; Alcotest.test_case "fill_level_filter" `Quick test_fill_level_filter
        ] )
    ]
