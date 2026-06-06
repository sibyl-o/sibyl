(** Cross-language parity for the Intent-Ack wire contract (Phase 3 / WS-D).

    The OptionIntent flows OCaml -> Python (OCaml is the brain, writes
    order_intent_<id>.json; Python is the hands). So parity means: the JSON
    OCaml emits is byte-for-byte what Python's [option_intent_from_json] reads,
    and vice-versa for the ack. The [python_golden] literals below are the exact
    compact output of Python's [to_json] in test_option_intent.py — if either
    side's record drifts, its test fails against the shared golden. *)

open! Core

(* MUST stay byte-identical to GOLDEN_INTENT in tests/unit/ipc/test_option_intent.py *)
let python_golden_intent =
  {|{"schema_version":1,"intent_id":"intent-abc","idempotency_key":"idem-1","leg_group_id":"spy-overlay","legs":[{"symbol":"SPY250920P00450000","underlying":"SPY","option_type":"put","strike_cents":45000,"expiry":"2026-09-20","side":"BUY","quantity":1,"limit_price_cents":800}],"book_sequence":7,"spot_at_calc_cents":45500,"valid_until_ts":"2026-06-05T00:05:00.000000Z","created_at":"2026-06-05T00:00:00.000000Z","source":"equity_overlay_hedger"}|}

(* MUST stay byte-identical to GOLDEN_ACK in test_option_intent.py *)
let python_golden_ack =
  {|{"schema_version":1,"intent_id":"intent-abc","status":"filled","broker_order_ids":["ord-1","ord-2"],"filled_quantity":1,"reason":"","acked_at":"2026-06-05T00:01:00.000000Z"}|}

let sample_intent () : Sibyl_ipc.Message.option_intent =
  { schema_version = 1
  ; intent_id = "intent-abc"
  ; idempotency_key = "idem-1"
  ; leg_group_id = "spy-overlay"
  ; legs =
      [ { symbol = "SPY250920P00450000"
        ; underlying = "SPY"
        ; option_type = "put"
        ; strike_cents = 45000
        ; expiry = "2026-09-20"
        ; side = "BUY"
        ; quantity = 1
        ; limit_price_cents = 800
        }
      ]
  ; book_sequence = 7
  ; spot_at_calc_cents = 45500
  ; valid_until_ts = "2026-06-05T00:05:00.000000Z"
  ; created_at = "2026-06-05T00:00:00.000000Z"
  ; source = "equity_overlay_hedger"
  ; correlation_id = None
  }

let sample_ack () : Sibyl_ipc.Message.option_ack =
  { schema_version = 1
  ; intent_id = "intent-abc"
  ; status = "filled"
  ; broker_order_ids = [ "ord-1"; "ord-2" ]
  ; filled_quantity = 1
  ; reason = ""
  ; acked_at = "2026-06-05T00:01:00.000000Z"
  ; correlation_id = None
  }

(* Python READS the intent — Python's golden must parse here (and the omitted
   optional [correlation_id] must read as None via [@yojson.option]). *)
let test_parses_python_golden_intent () =
  let x = Sibyl_ipc.Message.option_intent_of_yojson (Yojson.Safe.from_string python_golden_intent) in
  Alcotest.(check string) "intent_id" "intent-abc" x.intent_id;
  Alcotest.(check int) "book_sequence" 7 x.book_sequence;
  Alcotest.(check int) "spot_at_calc_cents" 45500 x.spot_at_calc_cents;
  Alcotest.(check int) "n_legs" 1 (List.length x.legs);
  Alcotest.(check int) "strike" 45000 (List.hd_exn x.legs).strike_cents;
  Alcotest.(check bool) "omitted correlation_id -> None" true (Option.is_none x.correlation_id)

(* OCaml WRITES the intent — its serialization must equal Python's golden byte
   for byte (field order + omitted optional). *)
let test_ocaml_intent_matches_golden () =
  let s = Yojson.Safe.to_string (Sibyl_ipc.Message.yojson_of_option_intent (sample_intent ())) in
  Alcotest.(check string) "ocaml intent json == python golden" python_golden_intent s

let test_intent_roundtrip () =
  let x = sample_intent () in
  let y = Sibyl_ipc.Message.option_intent_of_yojson (Sibyl_ipc.Message.yojson_of_option_intent x) in
  Alcotest.(check bool) "intent roundtrip" true (Poly.equal x y)

(* OCaml READS the ack — Python's ack golden must parse + match the sample. *)
let test_parses_python_golden_ack () =
  let a = Sibyl_ipc.Message.option_ack_of_yojson (Yojson.Safe.from_string python_golden_ack) in
  Alcotest.(check bool) "ack == sample" true (Poly.equal (sample_ack ()) a)

let test_ack_roundtrip () =
  let a = sample_ack () in
  let b = Sibyl_ipc.Message.option_ack_of_yojson (Sibyl_ipc.Message.yojson_of_option_ack a) in
  Alcotest.(check bool) "ack roundtrip" true (Poly.equal a b)

(* The brain half: Bridge.write_option_intent writes order_intent_<id>.json that
   the Python OptionExecutionEngine reads — round-trip it through the file. *)
let test_bridge_writes_intent_file () =
  let dir =
    Core_unix.mkdtemp (Stdlib.Filename.get_temp_dir_name () ^/ "sibyl-dx-intent-test")
  in
  let bridge = Sibyl_ipc.Bridge.create ~base_dir:dir () in
  let intent = sample_intent () in
  (match Sibyl_ipc.Bridge.write_option_intent bridge intent with
   | Ok () -> ()
   | Error e -> Alcotest.failf "write_option_intent failed: %s" e);
  let path = dir ^/ Printf.sprintf "order_intent_%s.json" intent.intent_id in
  Alcotest.(check bool) "intent file exists" true (Sys_unix.file_exists_exn path);
  let parsed =
    Sibyl_ipc.Message.option_intent_of_yojson (Yojson.Safe.from_string (In_channel.read_all path))
  in
  Alcotest.(check bool) "file round-trips to the same intent" true (Poly.equal intent parsed)

let () =
  Alcotest.run
    "option_intent"
    [ ( "parity"
      , [ Alcotest.test_case "parses_python_golden_intent" `Quick test_parses_python_golden_intent
        ; Alcotest.test_case "ocaml_intent_matches_golden" `Quick test_ocaml_intent_matches_golden
        ; Alcotest.test_case "parses_python_golden_ack" `Quick test_parses_python_golden_ack
        ] )
    ; ( "roundtrip"
      , [ Alcotest.test_case "intent" `Quick test_intent_roundtrip
        ; Alcotest.test_case "ack" `Quick test_ack_roundtrip
        ; Alcotest.test_case "bridge_writes_intent_file" `Quick test_bridge_writes_intent_file
        ] )
    ]
