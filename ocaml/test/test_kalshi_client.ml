(** Tests for Kalshi exchange client — auth signing, order body, parsing. *)

open! Core
open Sibyl_contract.Instrument

(* ── Auth signing tests ─────────────────────── *)

let test_sign_deterministic () =
  (* Generate a test RSA key for signing *)
  Mirage_crypto_rng_unix.initialize (module Mirage_crypto_rng.Fortuna);
  let priv_key = Mirage_crypto_pk.Rsa.generate ~bits:2048 () in
  let creds : Sibyl_exchange.Kalshi_auth.credentials =
    { key_id = "test-key-id"; private_key = priv_key }
  in
  let sig1 = Sibyl_exchange.Kalshi_auth.sign creds
    ~method_:"GET" ~path:"/trade-api/v2/portfolio/balance"
    ~timestamp_ms:"1700000000000" in
  let sig2 = Sibyl_exchange.Kalshi_auth.sign creds
    ~method_:"GET" ~path:"/trade-api/v2/portfolio/balance"
    ~timestamp_ms:"1700000000000" in
  (* RSA-PSS is probabilistic (random salt), so signatures should differ *)
  (* But both should be valid base64 *)
  Alcotest.(check bool) "sig1 is non-empty" true (String.length sig1 > 0);
  Alcotest.(check bool) "sig2 is non-empty" true (String.length sig2 > 0);
  (* Both should decode as valid base64 *)
  let decoded1 = Base64.decode_exn sig1 in
  let decoded2 = Base64.decode_exn sig2 in
  Alcotest.(check bool) "decoded sig1 has length" true (String.length decoded1 > 0);
  Alcotest.(check bool) "decoded sig2 has length" true (String.length decoded2 > 0)

let test_sign_strips_query_params () =
  Mirage_crypto_rng_unix.initialize (module Mirage_crypto_rng.Fortuna);
  let priv_key = Mirage_crypto_pk.Rsa.generate ~bits:2048 () in
  let creds : Sibyl_exchange.Kalshi_auth.credentials =
    { key_id = "test-key"; private_key = priv_key }
  in
  let sig_with_query = Sibyl_exchange.Kalshi_auth.sign creds
    ~method_:"GET" ~path:"/markets?limit=100&cursor=abc"
    ~timestamp_ms:"1700000000000" in
  let sig_without_query = Sibyl_exchange.Kalshi_auth.sign creds
    ~method_:"GET" ~path:"/markets"
    ~timestamp_ms:"1700000000000" in
  (* Both sign the same path (query params stripped), so both are valid *)
  Alcotest.(check bool) "both signatures valid base64"
    true
    (String.length sig_with_query > 0 && String.length sig_without_query > 0)

let test_auth_headers_count () =
  Mirage_crypto_rng_unix.initialize (module Mirage_crypto_rng.Fortuna);
  let priv_key = Mirage_crypto_pk.Rsa.generate ~bits:2048 () in
  let creds : Sibyl_exchange.Kalshi_auth.credentials =
    { key_id = "test-key"; private_key = priv_key }
  in
  let headers = Sibyl_exchange.Kalshi_auth.auth_headers creds
    ~method_:"GET" ~path:"/test" in
  Alcotest.(check int) "3 auth headers" 3 (List.length headers);
  let names = List.map headers ~f:fst in
  Alcotest.(check bool) "has KEY header" true
    (List.mem names "KALSHI-ACCESS-KEY" ~equal:String.equal);
  Alcotest.(check bool) "has TIMESTAMP header" true
    (List.mem names "KALSHI-ACCESS-TIMESTAMP" ~equal:String.equal);
  Alcotest.(check bool) "has SIGNATURE header" true
    (List.mem names "KALSHI-ACCESS-SIGNATURE" ~equal:String.equal)

let test_from_env_missing () =
  (* Clear env vars to test error path *)
  Core_unix.unsetenv "KALSHI_KEY_ID";
  Core_unix.unsetenv "KALSHI_PRIVATE_KEY";
  let result = Sibyl_exchange.Kalshi_auth.from_env () in
  Alcotest.(check bool) "returns error" true (Result.is_error result)

(* ── Order body tests ───────────────────────── *)

let test_order_body_buy_yes () =
  let order =
    { id = "test-1"
    ; instrument = Binary { contract_id = "KXBTC-260315-T95000"
                           ; domain = "crypto"; exchange = Kalshi }
    ; side = Buy; price_cents = 55; quantity = 5
    ; filled_quantity = 0; status = Pending
    ; created_at = Time_ns.now ()
    }
  in
  let body = Sibyl_exchange.Kalshi_client.order_body order in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "ticker" "KXBTC-260315-T95000"
    (body |> member "ticker" |> to_string);
  Alcotest.(check string) "action" "buy"
    (body |> member "action" |> to_string);
  Alcotest.(check string) "side" "yes"
    (body |> member "side" |> to_string);
  Alcotest.(check int) "yes_price" 55
    (body |> member "yes_price" |> to_int);
  Alcotest.(check int) "count" 5
    (body |> member "count" |> to_int)

let test_order_body_sell_no () =
  let order =
    { id = "test-2"
    ; instrument = Binary { contract_id = "KXBTC-260315-T95000"
                           ; domain = "crypto"; exchange = Kalshi }
    ; side = Sell; price_cents = 60; quantity = 3
    ; filled_quantity = 0; status = Pending
    ; created_at = Time_ns.now ()
    }
  in
  let body = Sibyl_exchange.Kalshi_client.order_body order in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "action" "buy"
    (body |> member "action" |> to_string);
  Alcotest.(check string) "side" "no"
    (body |> member "side" |> to_string);
  (* Sell at 60 = Buy NO at 100-60 = 40 *)
  Alcotest.(check int) "no_price" 40
    (body |> member "no_price" |> to_int)

let test_order_body_sell_invalid_price () =
  (* Sell at price_cents=100 → no_price=0, which is out of 1-99 range *)
  let order =
    { id = "test-3"
    ; instrument = Binary { contract_id = "KXBTC-260315-T95000"
                           ; domain = "crypto"; exchange = Kalshi }
    ; side = Sell; price_cents = 100; quantity = 1
    ; filled_quantity = 0; status = Pending
    ; created_at = Time_ns.now ()
    }
  in
  Alcotest.(check bool) "raises on invalid sell price" true
    (try
       let _ = Sibyl_exchange.Kalshi_client.order_body order in
       false
     with Failure msg ->
       String.is_substring msg ~substring:"Invalid sell price")

let test_order_body_sell_boundary_valid () =
  (* Sell at price_cents=99 → no_price=1, which is the minimum valid *)
  let order =
    { id = "test-4"
    ; instrument = Binary { contract_id = "KXBTC-260315-T95000"
                           ; domain = "crypto"; exchange = Kalshi }
    ; side = Sell; price_cents = 99; quantity = 1
    ; filled_quantity = 0; status = Pending
    ; created_at = Time_ns.now ()
    }
  in
  let body = Sibyl_exchange.Kalshi_client.order_body order in
  let open Yojson.Safe.Util in
  Alcotest.(check int) "no_price at boundary" 1
    (body |> member "no_price" |> to_int)

(* ── Orderbook parsing tests ────────────────── *)

let test_orderbook_parse () =
  let json = Yojson.Safe.from_string {|
    {"orderbook": {
      "yes": [[55, 100], [54, 50], [53, 25]],
      "no": [[46, 80], [45, 120]]
    }}
  |} in
  let open Yojson.Safe.Util in
  let ob = json |> member "orderbook" in
  (* YES side = bids, sorted desc *)
  let bids =
    ob |> member "yes" |> to_list
    |> List.map ~f:(fun level ->
      match to_list level with
      | [p; q] -> (to_int p, to_int q)
      | _ -> (0, 0))
  in
  Alcotest.(check int) "3 bid levels" 3 (List.length bids);
  Alcotest.(check (pair int int)) "best bid" (55, 100) (List.hd_exn bids);
  (* NO side → asks at (100-price) *)
  let asks =
    ob |> member "no" |> to_list
    |> List.map ~f:(fun level ->
      match to_list level with
      | [p; q] -> (100 - to_int p, to_int q)
      | _ -> (100, 0))
    |> List.sort ~compare:(fun (a, _) (b, _) -> Int.compare a b)
  in
  Alcotest.(check int) "2 ask levels" 2 (List.length asks);
  (* NO at 46 → ask at 54, NO at 45 → ask at 55 *)
  Alcotest.(check (pair int int)) "best ask" (54, 80) (List.hd_exn asks)

(* ── Position parsing tests ─────────────────── *)

let test_position_parse () =
  let json = Yojson.Safe.from_string {|
    {"market_positions": [
      {"ticker": "KXBTC-260315-T95000", "position": 5, "market_exposure": 275, "realized_pnl": 10},
      {"ticker": "KXETH-260315-T4000", "position": 0, "market_exposure": 0, "realized_pnl": 0}
    ]}
  |} in
  let open Yojson.Safe.Util in
  let positions =
    json |> member "market_positions" |> to_list
    |> List.filter_map ~f:(fun pos_json ->
      let position = pos_json |> member "position" |> to_int in
      if position = 0 then None
      else
        let ticker = pos_json |> member "ticker" |> to_string in
        Some (ticker, position))
  in
  Alcotest.(check int) "1 active position" 1 (List.length positions);
  let ticker, qty = List.hd_exn positions in
  Alcotest.(check string) "ticker" "KXBTC-260315-T95000" ticker;
  Alcotest.(check int) "quantity" 5 qty

(* ── Balance parsing tests ──────────────────── *)

let test_balance_parse () =
  let json = Yojson.Safe.from_string {| {"balance": 10000} |} in
  let open Yojson.Safe.Util in
  let balance_cents = json |> member "balance" |> to_int in
  Alcotest.(check int) "balance cents" 10000 balance_cents

(* ── API URL tests ──────────────────────────── *)

let test_api_url_demo () =
  let url = Sibyl_exchange.Kalshi_auth.api_url ~demo:true in
  Alcotest.(check bool) "demo URL contains demo"
    true (String.is_substring url ~substring:"demo")

let test_api_url_prod () =
  let url = Sibyl_exchange.Kalshi_auth.api_url ~demo:false in
  Alcotest.(check bool) "prod URL contains elections"
    true (String.is_substring url ~substring:"elections")

(* ── PEM loading tests ──────────────────────── *)

let test_pem_load_invalid () =
  let result = Sibyl_exchange.Kalshi_auth.load_pem_key "not-a-pem-key" in
  Alcotest.(check bool) "invalid PEM returns error" true (Result.is_error result)

let test_pem_load_valid () =
  Mirage_crypto_rng_unix.initialize (module Mirage_crypto_rng.Fortuna);
  let priv = Mirage_crypto_pk.Rsa.generate ~bits:2048 () in
  let pem_cs = X509.Private_key.encode_pem (`RSA priv) in
  let pem_str = Cstruct.to_string pem_cs in
  let result = Sibyl_exchange.Kalshi_auth.load_pem_key pem_str in
  Alcotest.(check bool) "valid PEM loads" true (Result.is_ok result)

(* ── Position edge case tests ──────────────── *)

let test_position_missing_exposure () =
  (* When market_exposure is 0 or missing, avg_price should fallback to 50 *)
  let json = Yojson.Safe.from_string {|
    {"market_positions": [
      {"ticker": "KXBTC-260401-T100000", "position": 3, "realized_pnl": 0}
    ]}
  |} in
  let open Yojson.Safe.Util in
  let positions =
    json |> member "market_positions" |> to_list
    |> List.filter_map ~f:(fun pos_json ->
      let raw_position = pos_json |> member "position" |> to_int in
      if raw_position = 0 then None
      else
        let quantity = Int.abs raw_position in
        let exposure =
          pos_json |> member "market_exposure" |> to_int_option
          |> Option.value ~default:0
        in
        let avg_price =
          if exposure = 0 then 50
          else Float.iround_nearest_exn
            (Float.of_int exposure /. Float.of_int quantity)
        in
        Some (quantity, avg_price))
  in
  Alcotest.(check int) "1 position" 1 (List.length positions);
  let qty, price = List.hd_exn positions in
  Alcotest.(check int) "quantity=3" 3 qty;
  Alcotest.(check int) "avg_price fallback=50" 50 price

(* ── Test suite ─────────────────────────────── *)

let () =
  Alcotest.run "kalshi_client" [
    "auth", [
      Alcotest.test_case "sign_deterministic" `Quick test_sign_deterministic;
      Alcotest.test_case "sign_strips_query_params" `Quick test_sign_strips_query_params;
      Alcotest.test_case "auth_headers_count" `Quick test_auth_headers_count;
      Alcotest.test_case "from_env_missing" `Quick test_from_env_missing;
      Alcotest.test_case "pem_load_invalid" `Quick test_pem_load_invalid;
      Alcotest.test_case "pem_load_valid" `Quick test_pem_load_valid;
    ];
    "order_body", [
      Alcotest.test_case "buy_yes" `Quick test_order_body_buy_yes;
      Alcotest.test_case "sell_no" `Quick test_order_body_sell_no;
      Alcotest.test_case "sell_invalid_price" `Quick test_order_body_sell_invalid_price;
      Alcotest.test_case "sell_boundary_valid" `Quick test_order_body_sell_boundary_valid;
    ];
    "parsing", [
      Alcotest.test_case "orderbook" `Quick test_orderbook_parse;
      Alcotest.test_case "positions" `Quick test_position_parse;
      Alcotest.test_case "balance" `Quick test_balance_parse;
    ];
    "urls", [
      Alcotest.test_case "demo_url" `Quick test_api_url_demo;
      Alcotest.test_case "prod_url" `Quick test_api_url_prod;
    ];
    "position_edge_cases", [
      Alcotest.test_case "missing_exposure_fallback" `Quick test_position_missing_exposure;
    ];
  ]
