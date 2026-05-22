(** Tests for IPC signal consumer — reads Python ML signals and converts
    to OCaml strategy signals. *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_trading

(* ── Helpers ─────────────────────────────────── *)

let tmp_base () =
  (* mkdtemp (not mkdir_p + Random.int) so we get a guaranteed-fresh dir.
     The previous pattern collided with stale dirs from prior runs on the
     gmk runner pool, and Bridge.create's cleanup_stale conservatively
     preserves files of "ownership unclear" — which caused
     test_consume_empty to see a 40h-old signals.json and fail. *)
  Core_unix.mkdtemp "/tmp/sibyl_dx_test_sc_"

let make_bridge () =
  let base_dir = tmp_base () in
  Sibyl_ipc.Bridge.create ~base_dir ()

let now_iso () =
  let now = Time_float.now () in
  Time_float.to_string_iso8601_basic now ~zone:Time_float.Zone.utc

let btc_perp =
  Future { underlying = "BTC"
         ; expiry = Perpetual
         ; multiplier = 1
         ; tick_size_cents = 1
         ; exchange = Deribit }

let eth_perp =
  Future { underlying = "ETH"
         ; expiry = Perpetual
         ; multiplier = 1
         ; tick_size_cents = 1
         ; exchange = Deribit }

let write_signals bridge (sigs : Sibyl_ipc.Message.ml_signal list) =
  let queue : Sibyl_ipc.Message.signal_queue =
    { signals = sigs; updated_at = now_iso (); correlation_id = None }
  in
  let json = Sibyl_ipc.Message.yojson_of_signal_queue queue in
  let path = bridge.Sibyl_ipc.Bridge.base_dir ^/ "signals.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json)

let make_consumer bridge =
  Signal_consumer.create bridge ~default_quantity:1 ~max_quantity:10

let empty_ob inst =
  { instrument = inst; bids = []; asks = []; timestamp = Time_ns.now () }

(* ── Test 1: Consume empty → empty list ────── *)

let test_consume_empty () =
  let bridge = make_bridge () in
  let sc = make_consumer bridge in
  let signals =
    Signal_consumer.consume sc
      ~instruments:[ btc_perp ] ~orderbooks:[ empty_ob btc_perp ]
  in
  Alcotest.(check int) "no signals" 0 (List.length signals)

(* ── Test 2: Consume filters instruments ───── *)

let test_consume_filters_instruments () =
  let bridge = make_bridge () in
  let sc = make_consumer bridge in
  write_signals bridge
    [ { instrument = "BTC-PERPETUAL"; side = "BUY"; confidence = 0.8
      ; regime = 0; source = "crypto_v11"; created_at = now_iso () }
    ; { instrument = "SOL-PERPETUAL"; side = "SELL"; confidence = 0.7
      ; regime = 1; source = "crypto_v11"; created_at = now_iso () }
    ];
  (* Only subscribe to BTC, not SOL *)
  let signals =
    Signal_consumer.consume sc
      ~instruments:[ btc_perp ] ~orderbooks:[ empty_ob btc_perp ]
  in
  Alcotest.(check int) "only BTC" 1 (List.length signals)

(* ── Test 3: Converts side BUY/SELL ────────── *)

let test_consume_converts_side () =
  let bridge = make_bridge () in
  let sc = make_consumer bridge in
  write_signals bridge
    [ { instrument = "BTC-PERPETUAL"; side = "BUY"; confidence = 0.9
      ; regime = 0; source = "crypto_v11"; created_at = now_iso () }
    ; { instrument = "ETH-PERPETUAL"; side = "SELL"; confidence = 0.8
      ; regime = 2; source = "crypto_v11"; created_at = now_iso () }
    ];
  let signals =
    Signal_consumer.consume sc
      ~instruments:[ btc_perp; eth_perp ]
      ~orderbooks:[ empty_ob btc_perp; empty_ob eth_perp ]
  in
  Alcotest.(check int) "2 signals" 2 (List.length signals);
  let btc_sig = List.hd_exn signals in
  let eth_sig = List.nth_exn signals 1 in
  Alcotest.(check bool) "BTC buy" true ([%compare.equal: side] btc_sig.side Buy);
  Alcotest.(check bool) "ETH sell" true ([%compare.equal: side] eth_sig.side Sell)

(* ── Test 4: Skips already-processed signals ── *)

let test_consume_skips_old () =
  let bridge = make_bridge () in
  let sc = make_consumer bridge in
  let ts1 = now_iso () in
  write_signals bridge
    [ { instrument = "BTC-PERPETUAL"; side = "BUY"; confidence = 0.8
      ; regime = 0; source = "crypto_v11"; created_at = ts1 } ];
  (* First consume processes it *)
  let signals1 =
    Signal_consumer.consume sc
      ~instruments:[ btc_perp ] ~orderbooks:[ empty_ob btc_perp ]
  in
  Alcotest.(check int) "first consume" 1 (List.length signals1);
  (* Same signal again — should be skipped *)
  let signals2 =
    Signal_consumer.consume sc
      ~instruments:[ btc_perp ] ~orderbooks:[ empty_ob btc_perp ]
  in
  Alcotest.(check int) "second consume (old)" 0 (List.length signals2)

(* ── Test 5: Ack clears queue ──────────────── *)

let test_ack_clears_queue () =
  let bridge = make_bridge () in
  let sc = make_consumer bridge in
  write_signals bridge
    [ { instrument = "BTC-PERPETUAL"; side = "BUY"; confidence = 0.8
      ; regime = 0; source = "crypto_v11"; created_at = now_iso () } ];
  Signal_consumer.ack sc;
  match Sibyl_ipc.Bridge.read_signals bridge with
  | Ok None -> ()  (* expected — file cleared *)
  | Ok (Some _) -> Alcotest.fail "expected signals cleared"
  | Error _ -> Alcotest.fail "unexpected error"

(* ── Test 6: Merge — native priority ────────── *)

let test_merge_native_priority () =
  let native : Strategy_intf.signal list =
    [ { instrument = btc_perp; side = Buy; price_cents = 5000
      ; quantity = 3; reason = "native strategy" } ]
  in
  let external_ : Strategy_intf.signal list =
    [ { instrument = btc_perp; side = Sell; price_cents = 4900
      ; quantity = 5; reason = "ipc:crypto_v11" } ]
  in
  let merged = Signal_consumer.merge_signals ~native ~external_ in
  Alcotest.(check int) "only native" 1 (List.length merged);
  let sig_ = List.hd_exn merged in
  Alcotest.(check bool) "is buy" true ([%compare.equal: side] sig_.side Buy);
  Alcotest.(check string) "native reason" "native strategy" sig_.reason

(* ── Test 7: Merge — both kept for different instruments ── *)

let test_merge_both_kept () =
  let native : Strategy_intf.signal list =
    [ { instrument = btc_perp; side = Buy; price_cents = 5000
      ; quantity = 3; reason = "native" } ]
  in
  let external_ : Strategy_intf.signal list =
    [ { instrument = eth_perp; side = Sell; price_cents = 3000
      ; quantity = 2; reason = "ipc" } ]
  in
  let merged = Signal_consumer.merge_signals ~native ~external_ in
  Alcotest.(check int) "both kept" 2 (List.length merged)

(* ── Test 8: Quantity scales with confidence ── *)

let test_quantity_from_confidence () =
  let bridge = make_bridge () in
  let sc = make_consumer bridge in
  write_signals bridge
    [ { instrument = "BTC-PERPETUAL"; side = "BUY"; confidence = 1.0
      ; regime = 0; source = "crypto_v11"; created_at = now_iso () } ];
  let signals =
    Signal_consumer.consume sc
      ~instruments:[ btc_perp ] ~orderbooks:[ empty_ob btc_perp ]
  in
  let sig_ = List.hd_exn signals in
  Alcotest.(check int) "max qty at conf=1.0" 10 sig_.quantity

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "signal_consumer"
    [ ( "consume"
      , [ Alcotest.test_case "empty" `Quick test_consume_empty
        ; Alcotest.test_case "filters_instruments" `Quick test_consume_filters_instruments
        ; Alcotest.test_case "converts_side" `Quick test_consume_converts_side
        ; Alcotest.test_case "skips_old" `Quick test_consume_skips_old
        ; Alcotest.test_case "qty_confidence" `Quick test_quantity_from_confidence
        ] )
    ; ( "ack"
      , [ Alcotest.test_case "clears_queue" `Quick test_ack_clears_queue ] )
    ; ( "merge"
      , [ Alcotest.test_case "native_priority" `Quick test_merge_native_priority
        ; Alcotest.test_case "both_kept" `Quick test_merge_both_kept
        ] )
    ]
