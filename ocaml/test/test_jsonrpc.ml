(** Tests for Deribit JSON-RPC 2.0 codec. *)

open Sibyl_exchange.Deribit_jsonrpc

(* ── Helpers ─────────────────────────────────── *)

(* ── Encoding ────────────────────────────────── *)

let test_encode_basic () =
  let req = make_request ~id:1 ~method_:"public/auth" ~params:[] in
  let json_str = encode_request req in
  let json = Yojson.Safe.from_string json_str in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "jsonrpc version" "2.0" (json |> member "jsonrpc" |> to_string);
  Alcotest.(check int) "id" 1 (json |> member "id" |> to_int);
  Alcotest.(check string) "method" "public/auth" (json |> member "method" |> to_string)

let test_encode_with_params () =
  let req = make_request ~id:42
      ~method_:"public/auth"
      ~params:[ "grant_type", `String "client_credentials"
              ; "client_id", `String "my_id"
              ] in
  let json_str = encode_request req in
  let json = Yojson.Safe.from_string json_str in
  let open Yojson.Safe.Util in
  let params = json |> member "params" in
  Alcotest.(check string) "grant_type"
    "client_credentials"
    (params |> member "grant_type" |> to_string);
  Alcotest.(check string) "client_id" "my_id"
    (params |> member "client_id" |> to_string)

let test_encode_roundtrip () =
  let req = make_request ~id:7 ~method_:"private/buy"
      ~params:[ "instrument_name", `String "BTC-PERPETUAL"
              ; "amount", `Float 1.0
              ] in
  let encoded = encode_request req in
  let json = Yojson.Safe.from_string encoded in
  let open Yojson.Safe.Util in
  Alcotest.(check int) "roundtrip id" 7 (json |> member "id" |> to_int);
  Alcotest.(check string) "roundtrip method" "private/buy"
    (json |> member "method" |> to_string)

(* ── Decoding responses ──────────────────────── *)

let test_decode_success_response () =
  let raw = {|{"jsonrpc":"2.0","id":1,"result":{"access_token":"abc123"}}|} in
  match decode_incoming raw with
  | Ok (Response r) ->
    Alcotest.(check int) "id" 1 r.id;
    Alcotest.(check bool) "has result" true (Option.is_some r.result);
    Alcotest.(check bool) "no error" true (Option.is_none r.error)
  | Ok (Notification _) -> Alcotest.fail "Expected Response, got Notification"
  | Error e -> Alcotest.fail (Printf.sprintf "Decode failed: %s" e)

let test_decode_error_response () =
  let raw = {|{"jsonrpc":"2.0","id":5,"error":{"code":13004,"message":"invalid_credentials"}}|} in
  match decode_incoming raw with
  | Ok (Response r) ->
    Alcotest.(check int) "id" 5 r.id;
    Alcotest.(check bool) "no result" true (Option.is_none r.result);
    (match r.error with
     | Some e ->
       Alcotest.(check int) "error code" 13004 e.code;
       Alcotest.(check string) "error message" "invalid_credentials" e.message
     | None -> Alcotest.fail "Expected error")
  | _ -> Alcotest.fail "Expected error Response"

let test_decode_null_result () =
  let raw = {|{"jsonrpc":"2.0","id":3,"result":null}|} in
  match decode_incoming raw with
  | Ok (Response r) ->
    Alcotest.(check int) "id" 3 r.id;
    Alcotest.(check bool) "null result" true (Option.is_none r.result);
    Alcotest.(check bool) "no error" true (Option.is_none r.error)
  | _ -> Alcotest.fail "Expected Response"

(* ── Decoding notifications ──────────────────── *)

let test_decode_notification () =
  let raw = {|{"jsonrpc":"2.0","method":"subscription","params":{"channel":"book.BTC-PERPETUAL.raw","data":{"bids":[]}}}|} in
  match decode_incoming raw with
  | Ok (Notification n) ->
    Alcotest.(check string) "channel" "book.BTC-PERPETUAL.raw" n.channel;
    Alcotest.(check bool) "has data" true (not (Yojson.Safe.equal n.data `Null))
  | Ok (Response _) -> Alcotest.fail "Expected Notification, got Response"
  | Error e -> Alcotest.fail (Printf.sprintf "Decode failed: %s" e)

let test_decode_trade_notification () =
  let raw = {|{"jsonrpc":"2.0","method":"subscription","params":{"channel":"trades.BTC-PERPETUAL.raw","data":[{"price":95000.0,"amount":0.5}]}}|} in
  match decode_incoming raw with
  | Ok (Notification n) ->
    Alcotest.(check string) "channel" "trades.BTC-PERPETUAL.raw" n.channel
  | _ -> Alcotest.fail "Expected Notification"

(* ── Error cases ─────────────────────────────── *)

let test_decode_invalid_json () =
  match decode_incoming "not json at all" with
  | Error msg ->
    Alcotest.(check bool) "mentions invalid" true
      (String.length msg > 0)
  | Ok _ -> Alcotest.fail "Expected error on invalid JSON"

let test_decode_missing_channel () =
  let raw = {|{"jsonrpc":"2.0","method":"subscription","params":{"data":123}}|} in
  match decode_incoming raw with
  | Error _ -> ()  (* expected — no channel *)
  | Ok _ -> Alcotest.fail "Expected error on missing channel"

let test_decode_non_int_id () =
  let raw = {|{"jsonrpc":"2.0","id":"string_id","result":null}|} in
  match decode_incoming raw with
  | Error msg ->
    Alcotest.(check bool) "error about id" true (String.length msg > 0)
  | Ok _ -> Alcotest.fail "Expected error on string id"

let test_make_request_empty_params () =
  let req = make_request ~id:0 ~method_:"public/test" ~params:[] in
  Alcotest.(check int) "id is 0" 0 req.id;
  Alcotest.(check string) "method" "public/test" req.method_;
  let encoded = encode_request req in
  let json = Yojson.Safe.from_string encoded in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "params is empty obj" "{}"
    (json |> member "params" |> Yojson.Safe.to_string)

(* ── Test runner ─────────────────────────────── *)

let () =
  Alcotest.run
    "jsonrpc"
    [ ( "encoding"
      , [ Alcotest.test_case "basic" `Quick test_encode_basic
        ; Alcotest.test_case "with_params" `Quick test_encode_with_params
        ; Alcotest.test_case "roundtrip" `Quick test_encode_roundtrip
        ; Alcotest.test_case "empty_params" `Quick test_make_request_empty_params
        ] )
    ; ( "decode_response"
      , [ Alcotest.test_case "success" `Quick test_decode_success_response
        ; Alcotest.test_case "error" `Quick test_decode_error_response
        ; Alcotest.test_case "null_result" `Quick test_decode_null_result
        ] )
    ; ( "decode_notification"
      , [ Alcotest.test_case "orderbook" `Quick test_decode_notification
        ; Alcotest.test_case "trades" `Quick test_decode_trade_notification
        ] )
    ; ( "error_cases"
      , [ Alcotest.test_case "invalid_json" `Quick test_decode_invalid_json
        ; Alcotest.test_case "missing_channel" `Quick test_decode_missing_channel
        ; Alcotest.test_case "non_int_id" `Quick test_decode_non_int_id
        ] )
    ]
