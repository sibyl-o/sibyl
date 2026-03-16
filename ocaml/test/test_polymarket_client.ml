(** Tests for Polymarket exchange client — HMAC signing, order body, parsing. *)

open! Core
open Sibyl_contract.Instrument

(* ── HMAC signing tests ─────────────────────── *)

let test_hmac_sign_basic () =
  (* Test with known values *)
  let secret_raw = "test-secret-key-123456" in
  let api_secret = Sibyl_exchange.Polymarket_auth.base64url_encode secret_raw in
  let creds : Sibyl_exchange.Polymarket_auth.credentials =
    { api_key = "test-uuid"
    ; api_secret
    ; passphrase = "test-pass"
    ; address = "0x1234567890abcdef"
    }
  in
  let sig1 = Sibyl_exchange.Polymarket_auth.sign creds
    ~method_:"GET" ~path:"/book" ~timestamp:"1700000000" () in
  let sig2 = Sibyl_exchange.Polymarket_auth.sign creds
    ~method_:"GET" ~path:"/book" ~timestamp:"1700000000" () in
  (* HMAC is deterministic — same inputs = same output *)
  Alcotest.(check string) "HMAC is deterministic" sig1 sig2;
  (* Verify non-empty *)
  Alcotest.(check bool) "signature non-empty" true (String.length sig1 > 0)

let test_hmac_different_timestamps () =
  let secret_raw = "test-secret-key-123456" in
  let api_secret = Sibyl_exchange.Polymarket_auth.base64url_encode secret_raw in
  let creds : Sibyl_exchange.Polymarket_auth.credentials =
    { api_key = "test-uuid"; api_secret
    ; passphrase = "test-pass"; address = "0x1234" }
  in
  let sig1 = Sibyl_exchange.Polymarket_auth.sign creds
    ~method_:"GET" ~path:"/book" ~timestamp:"1700000000" () in
  let sig2 = Sibyl_exchange.Polymarket_auth.sign creds
    ~method_:"GET" ~path:"/book" ~timestamp:"1700000001" () in
  Alcotest.(check bool) "different timestamps → different sigs"
    true (not (String.equal sig1 sig2))

let test_body_included_in_signature () =
  let secret_raw = "test-secret-key-123456" in
  let api_secret = Sibyl_exchange.Polymarket_auth.base64url_encode secret_raw in
  let creds : Sibyl_exchange.Polymarket_auth.credentials =
    { api_key = "test-uuid"; api_secret
    ; passphrase = "test-pass"; address = "0x1234" }
  in
  let sig_no_body = Sibyl_exchange.Polymarket_auth.sign creds
    ~method_:"POST" ~path:"/order" ~timestamp:"1700000000" () in
  let sig_with_body = Sibyl_exchange.Polymarket_auth.sign creds
    ~method_:"POST" ~path:"/order" ~timestamp:"1700000000"
    ~body:"{\"tokenID\": \"abc\"}" () in
  Alcotest.(check bool) "body changes signature"
    true (not (String.equal sig_no_body sig_with_body))

let test_auth_headers_count () =
  let secret_raw = "test-secret-key-123456" in
  let api_secret = Sibyl_exchange.Polymarket_auth.base64url_encode secret_raw in
  let creds : Sibyl_exchange.Polymarket_auth.credentials =
    { api_key = "test-uuid"; api_secret
    ; passphrase = "test-pass"; address = "0x1234" }
  in
  let headers = Sibyl_exchange.Polymarket_auth.auth_headers creds
    ~method_:"GET" ~path:"/test" () in
  Alcotest.(check int) "5 auth headers" 5 (List.length headers);
  let names = List.map headers ~f:fst in
  Alcotest.(check bool) "has ADDRESS" true
    (List.mem names "POLY_ADDRESS" ~equal:String.equal);
  Alcotest.(check bool) "has SIGNATURE" true
    (List.mem names "POLY_SIGNATURE" ~equal:String.equal);
  Alcotest.(check bool) "has TIMESTAMP" true
    (List.mem names "POLY_TIMESTAMP" ~equal:String.equal);
  Alcotest.(check bool) "has API_KEY" true
    (List.mem names "POLY_API_KEY" ~equal:String.equal);
  Alcotest.(check bool) "has PASSPHRASE" true
    (List.mem names "POLY_PASSPHRASE" ~equal:String.equal)

let test_from_env_missing () =
  Core_unix.unsetenv "POLYMARKET_API_KEY";
  Core_unix.unsetenv "POLYMARKET_API_SECRET";
  Core_unix.unsetenv "POLYMARKET_PASSPHRASE";
  Core_unix.unsetenv "POLYMARKET_ADDRESS";
  let result = Sibyl_exchange.Polymarket_auth.from_env () in
  Alcotest.(check bool) "returns error" true (Result.is_error result)

(* ── Base64url tests ────────────────────────── *)

let test_base64url_roundtrip () =
  let original = "hello world! special chars: +/=" in
  let encoded = Sibyl_exchange.Polymarket_auth.base64url_encode original in
  let decoded = Sibyl_exchange.Polymarket_auth.base64url_decode encoded in
  Alcotest.(check string) "roundtrip" original decoded

let test_base64url_no_padding () =
  let encoded = Sibyl_exchange.Polymarket_auth.base64url_encode "test" in
  Alcotest.(check bool) "no padding chars" true
    (not (String.is_suffix encoded ~suffix:"="))

(* ── Order body tests ───────────────────────── *)

let test_order_body_buy () =
  let order =
    { id = "test-1"
    ; instrument = Binary { contract_id = "token_abc123"
                           ; domain = "crypto"; exchange = Polymarket }
    ; side = Buy; price_cents = 55; quantity = 10
    ; filled_quantity = 0; status = Pending
    ; created_at = Time_ns.now ()
    }
  in
  let body = Sibyl_exchange.Polymarket_client.order_body order in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "tokenID" "token_abc123"
    (body |> member "tokenID" |> to_string);
  Alcotest.(check string) "side" "BUY"
    (body |> member "side" |> to_string);
  Alcotest.(check string) "price" "0.55"
    (body |> member "price" |> to_string);
  Alcotest.(check string) "size" "10"
    (body |> member "size" |> to_string);
  Alcotest.(check string) "orderType" "GTC"
    (body |> member "orderType" |> to_string)

let test_order_body_sell () =
  let order =
    { id = "test-2"
    ; instrument = Binary { contract_id = "token_xyz789"
                           ; domain = "economics"; exchange = Polymarket }
    ; side = Sell; price_cents = 70; quantity = 5
    ; filled_quantity = 0; status = Pending
    ; created_at = Time_ns.now ()
    }
  in
  let body = Sibyl_exchange.Polymarket_client.order_body order in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "side" "SELL"
    (body |> member "side" |> to_string);
  Alcotest.(check string) "price" "0.70"
    (body |> member "price" |> to_string)

(* ── Orderbook parsing tests ────────────────── *)

let test_polymarket_orderbook_parse () =
  let json = Yojson.Safe.from_string {|
    {
      "bids": [
        {"price": "0.55", "size": "100"},
        {"price": "0.54", "size": "50"}
      ],
      "asks": [
        {"price": "0.57", "size": "80"},
        {"price": "0.58", "size": "120"}
      ]
    }
  |} in
  let open Yojson.Safe.Util in
  let parse_levels side_json =
    to_list side_json
    |> List.filter_map ~f:(fun level ->
      let price = Float.of_string (level |> member "price" |> to_string) in
      let size = Float.to_int (Float.of_string (level |> member "size" |> to_string)) in
      if size > 0 then
        Some (Float.iround_nearest_exn (price *. 100.0), size)
      else None)
  in
  let bids = json |> member "bids" |> parse_levels in
  let asks = json |> member "asks" |> parse_levels in
  Alcotest.(check int) "2 bid levels" 2 (List.length bids);
  Alcotest.(check int) "2 ask levels" 2 (List.length asks);
  Alcotest.(check (pair int int)) "best bid" (55, 100) (List.hd_exn bids);
  Alcotest.(check (pair int int)) "best ask" (57, 80) (List.hd_exn asks)

(* ── URL tests ──────────────────────────────── *)

let test_urls () =
  Alcotest.(check bool) "CLOB URL"
    true (String.is_substring Sibyl_exchange.Polymarket_auth.clob_url ~substring:"clob");
  Alcotest.(check bool) "Gamma URL"
    true (String.is_substring Sibyl_exchange.Polymarket_auth.gamma_url ~substring:"gamma");
  Alcotest.(check bool) "Data URL"
    true (String.is_substring Sibyl_exchange.Polymarket_auth.data_url ~substring:"data")

(* ── Test suite ─────────────────────────────── *)

let () =
  Alcotest.run "polymarket_client" [
    "auth", [
      Alcotest.test_case "hmac_basic" `Quick test_hmac_sign_basic;
      Alcotest.test_case "different_timestamps" `Quick test_hmac_different_timestamps;
      Alcotest.test_case "body_in_signature" `Quick test_body_included_in_signature;
      Alcotest.test_case "auth_headers" `Quick test_auth_headers_count;
      Alcotest.test_case "from_env_missing" `Quick test_from_env_missing;
    ];
    "base64url", [
      Alcotest.test_case "roundtrip" `Quick test_base64url_roundtrip;
      Alcotest.test_case "no_padding" `Quick test_base64url_no_padding;
    ];
    "order_body", [
      Alcotest.test_case "buy" `Quick test_order_body_buy;
      Alcotest.test_case "sell" `Quick test_order_body_sell;
    ];
    "parsing", [
      Alcotest.test_case "orderbook" `Quick test_polymarket_orderbook_parse;
    ];
    "urls", [
      Alcotest.test_case "base_urls" `Quick test_urls;
    ];
  ]
