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
  Core_unix.mkdtemp (Stdlib.Filename.get_temp_dir_name () ^/ "sibyl_dx_test_sc_")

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

let fixture_signal ?(instrument = "BTC-PERPETUAL") ?(confidence = 0.8)
    ?(side = "BUY") created_at : Sibyl_ipc.Message.ml_signal =
  { instrument; side; confidence; regime = 0; source = "test"; created_at }

let consume_btc sc =
  Signal_consumer.consume sc ~instruments:[btc_perp] ~orderbooks:[empty_ob btc_perp]

let test_startup_invalid_age () =
  List.iter ["2000-01-01T00:00:00Z"; "bad"; "2099-01-01T00:00:00Z";
             "2026-09-17T12:00:00"] ~f:(fun created_at ->
    let bridge = make_bridge () in
    write_signals bridge [fixture_signal created_at];
    Alcotest.(check int) created_at 0 (List.length (consume_btc (make_consumer bridge))))

let test_invalid_confidence () =
  List.iter [-0.1; 1.1; Float.nan; Float.infinity] ~f:(fun confidence ->
    let bridge = make_bridge () in
    write_signals bridge [fixture_signal ~confidence (now_iso ())];
    Alcotest.(check int) "invalid confidence refused" 0
      (List.length (consume_btc (make_consumer bridge))))

let test_rejected_does_not_poison_watermark () =
  List.iter [fixture_signal "2099-01-01T00:00:00Z";
             fixture_signal ~instrument:"SOL-PERPETUAL" (now_iso ());
             fixture_signal ~side:"HOLD" (now_iso ())] ~f:(fun rejected ->
    let bridge = make_bridge () in
    let sc = make_consumer bridge in
    let older = Time_float.(to_string_iso8601_basic
      (sub (now ()) (Span.of_sec 10.)) ~zone:Zone.utc) in
    write_signals bridge [rejected];
    ignore (consume_btc sc : Strategy_intf.signal list);
    write_signals bridge [fixture_signal older];
    Alcotest.(check int) "rejected cannot suppress valid older signal" 1
      (List.length (consume_btc sc)))

let test_full_instrument_identity () =
  let dated = Future { underlying = "BTC"; expiry = Fixed (Date.of_string "2026-12-25")
                    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit } in
  Alcotest.(check bool) "perpetual never picks dated future" true
    (Option.equal equal_instrument (Some btc_perp)
       (Signal_consumer.match_instrument "BTC-PERPETUAL" [dated; btc_perp]));
  Alcotest.(check bool) "bare underlying refused" true
    (Option.is_none (Signal_consumer.match_instrument "BTC" [btc_perp]));
  let other = Future { underlying = "BTC"; expiry = Perpetual; multiplier = 1
                    ; tick_size_cents = 1; exchange = IBKR } in
  Alcotest.(check bool) "ambiguous exchange refused" true
    (Option.is_none (Signal_consumer.match_instrument "BTC-PERPETUAL" [btc_perp; other]));
  Alcotest.(check bool) "canonical perp alias accepted" true
    (Option.equal equal_instrument (Some btc_perp)
       (Signal_consumer.match_instrument "BTC-PERP" [btc_perp]))

let test_same_timestamp_batch () =
  let bridge = make_bridge () in
  let sc = make_consumer bridge in
  let created_at = now_iso () in
  write_signals bridge [fixture_signal created_at;
                         fixture_signal ~instrument:"ETH-PERPETUAL" created_at];
  let consume () = Signal_consumer.consume sc ~instruments:[btc_perp; eth_perp]
      ~orderbooks:[empty_ob btc_perp; empty_ob eth_perp] in
  Alcotest.(check int) "both admitted" 2 (List.length (consume ()));
  Alcotest.(check int) "same batch already consumed" 0 (List.length (consume ()))

let test_invalid_envelope () =
  List.iter ["2000-01-01T00:00:00Z"; "bad"; "2099-01-01T00:00:00Z"] ~f:(fun updated_at ->
    let bridge = make_bridge () in
    let queue : Sibyl_ipc.Message.signal_queue =
      { signals = [fixture_signal (now_iso ())]; updated_at; correlation_id = None } in
    Out_channel.write_all (bridge.base_dir ^/ "signals.json")
      ~data:(Yojson.Safe.to_string (Sibyl_ipc.Message.yojson_of_signal_queue queue));
    Alcotest.(check int) "bad envelope refused" 0
      (List.length (consume_btc (make_consumer bridge))))

let test_clock_boundaries () =
  let origin = "2026-09-17T12:00:00Z" in
  let now = Time_ns.of_string_with_utc_offset origin in
  let timestamp offset = Time_float.(to_string_iso8601_basic
      (add (of_string_with_utc_offset origin) (Span.of_sec offset)) ~zone:Zone.utc) in
  List.iter [(-300., 0., 1); (-301., 0., 0); (1., 1., 0); (0., -1., 0);
             (0., 0., 1); (-301., -301., 0)] ~f:(fun (signal_age, envelope_age, expected) ->
    let bridge = make_bridge () in
    let queue : Sibyl_ipc.Message.signal_queue =
      { signals = [fixture_signal (timestamp signal_age)]
      ; updated_at = timestamp envelope_age; correlation_id = None } in
    Out_channel.write_all (bridge.base_dir ^/ "signals.json")
      ~data:(Yojson.Safe.to_string (Sibyl_ipc.Message.yojson_of_signal_queue queue));
    let actual = Signal_consumer.consume ~now (make_consumer bridge)
      ~instruments:[btc_perp] ~orderbooks:[empty_ob btc_perp] in
    Alcotest.(check int) "signal and envelope boundary" expected (List.length actual));
  let queue : Sibyl_ipc.Message.signal_queue =
    { signals = [fixture_signal "2026-09-17T12:00:00"]
    ; updated_at = origin; correlation_id = None } in
  Alcotest.(check int) "timezone mandatory even when wall time is current" 0
    (List.length (Sibyl_ipc.Signal_admission.admit_queue ~now ~max_age_s:300. queue))

let test_constructor_numeric_validation () =
  let bridge = make_bridge () in
  List.iter [0.; -1.; Float.nan; Float.infinity] ~f:(fun max_age_s ->
    Alcotest.(check bool) "bad TTL refused" true
      (Result.is_error (Result.try_with (fun () ->
        Signal_consumer.create ~max_age_s bridge ~default_quantity:1 ~max_quantity:10))));
  List.iter [(0, 10); (-1, 10); (2, 1)] ~f:(fun (default_quantity, max_quantity) ->
    Alcotest.(check bool) "bad quantities refused" true
      (Result.is_error (Result.try_with (fun () ->
        Signal_consumer.create bridge ~default_quantity ~max_quantity))));
  List.iter [0.; 0.5; 1.] ~f:(fun confidence ->
    let quantity = Signal_consumer.quantity_from_confidence
      ~default_quantity:1 ~max_quantity:Int.max_value confidence in
    Alcotest.(check bool) "large finite integer quantity stays bounded" true
      (quantity >= 1 && quantity <= Int.max_value))

let test_binary_and_option_identity () =
  let binary exchange = Binary { contract_id = "KXCPI-26AUG-T0.1"; domain = "economics"; exchange } in
  let a = binary Kalshi and b = binary Polymarket in
  Alcotest.(check bool) "exact binary" true
    (Option.equal equal_instrument (Some a)
      (Signal_consumer.match_instrument (instrument_to_string a) [a]));
  Alcotest.(check bool) "ambiguous binary" true
    (Option.is_none (Signal_consumer.match_instrument (instrument_to_string a) [a;b]));
  let option strike_cents exchange = Option { underlying = "AAPL"; strike_cents
    ; expiry = Date.of_string "2026-12-18"; option_type = Call; style = American
    ; multiplier = 100; exchange } in
  let a = option 20000 Alpaca and b = option 20100 Alpaca in
  Alcotest.(check bool) "exact option never picks other strike" true
    (Option.equal equal_instrument (Some a)
      (Signal_consumer.match_instrument (instrument_to_string a) [b;a]));
  Alcotest.(check bool) "ambiguous option venue" true
    (Option.is_none (Signal_consumer.match_instrument (instrument_to_string a)
      [a;option 20000 IBKR]));
  Alcotest.(check bool) "sub-dollar canonical collision refused" true
    (Option.is_none (Signal_consumer.match_instrument (instrument_to_string a)
      [a;option 20050 Alpaca]));
  Alcotest.(check bool) "lone sub-dollar option has no lossless canonical symbol" true
    (Option.is_none (Signal_consumer.match_instrument (instrument_to_string a)
      [option 20050 Alpaca]));
  let named = Binary { contract_id = "BTC-PERPETUAL"; domain = "crypto"; exchange = Kalshi } in
  Alcotest.(check bool) "binary suffix is literal contract identity" true
    (Option.equal equal_instrument (Some named)
      (Signal_consumer.match_instrument (instrument_to_string named) [named]));
  Alcotest.(check bool) "identical subscription duplicate is unambiguous" true
    (Option.equal equal_instrument (Some a)
      (Signal_consumer.match_instrument (instrument_to_string a) [a;a]))

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "signal_consumer"
    [ ( "admission"
      , [ Alcotest.test_case "startup_age" `Quick test_startup_invalid_age
        ; Alcotest.test_case "confidence" `Quick test_invalid_confidence
        ; Alcotest.test_case "rejected_watermark" `Quick test_rejected_does_not_poison_watermark
        ; Alcotest.test_case "identity" `Quick test_full_instrument_identity
        ; Alcotest.test_case "same_timestamp" `Quick test_same_timestamp_batch
        ; Alcotest.test_case "envelope" `Quick test_invalid_envelope
        ; Alcotest.test_case "clock_boundaries" `Quick test_clock_boundaries
        ; Alcotest.test_case "numeric_validation" `Quick test_constructor_numeric_validation
        ; Alcotest.test_case "binary_option_identity" `Quick test_binary_and_option_identity ] )
    ; ( "consume"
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
