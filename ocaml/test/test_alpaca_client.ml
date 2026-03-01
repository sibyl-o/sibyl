(** Tests for Alpaca exchange client — unit tests with mock data.

    These test JSON parsing logic, instrument dispatch, and order building
    without making real HTTP calls. *)

open! Core
open Sibyl_contract.Instrument

(* ── Auth tests ────────────────────────────── *)

let test_auth_paper_url () =
  let creds : Sibyl_exchange.Alpaca_auth.credentials =
    { api_key = "test_key"; api_secret = "test_secret"; paper = true }
  in
  Alcotest.(check string) "paper url"
    "https://paper-api.alpaca.markets"
    (Sibyl_exchange.Alpaca_auth.trading_url creds)

let test_auth_live_url () =
  let creds : Sibyl_exchange.Alpaca_auth.credentials =
    { api_key = "test_key"; api_secret = "test_secret"; paper = false }
  in
  Alcotest.(check string) "live url"
    "https://api.alpaca.markets"
    (Sibyl_exchange.Alpaca_auth.trading_url creds)

let test_auth_data_url () =
  let creds : Sibyl_exchange.Alpaca_auth.credentials =
    { api_key = "test_key"; api_secret = "test_secret"; paper = true }
  in
  Alcotest.(check string) "data url"
    "https://data.alpaca.markets"
    (Sibyl_exchange.Alpaca_auth.data_url creds)

let test_auth_headers () =
  let creds : Sibyl_exchange.Alpaca_auth.credentials =
    { api_key = "PKtest123"; api_secret = "SKsecret456"; paper = true }
  in
  let headers = Sibyl_exchange.Alpaca_auth.auth_headers creds in
  Alcotest.(check int) "2 headers" 2 (List.length headers);
  let key_header = List.Assoc.find_exn headers ~equal:String.equal "APCA-API-KEY-ID" in
  Alcotest.(check string) "key" "PKtest123" key_header;
  let secret_header = List.Assoc.find_exn headers ~equal:String.equal "APCA-API-SECRET-KEY" in
  Alcotest.(check string) "secret" "SKsecret456" secret_header

(* ── Order body building ───────────────────── *)

let test_order_body_option () =
  let inst = Option
    { underlying = "AAPL"
    ; strike_cents = 15_000
    ; option_type = Call
    ; style = American
    ; expiry = Date.of_string "2025-06-20"
    ; multiplier = 100
    ; exchange = Alpaca
    }
  in
  let order : order =
    { id = ""
    ; instrument = inst
    ; side = Buy
    ; price_cents = 350  (* $3.50 *)
    ; quantity = 1
    ; filled_quantity = 0
    ; status = Pending
    ; created_at = Time_ns.now ()
    }
  in
  let body = Sibyl_exchange.Alpaca_client.order_body order in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "symbol" "AAPL250620C00150000"
    (body |> member "symbol" |> to_string);
  Alcotest.(check string) "side" "buy"
    (body |> member "side" |> to_string);
  Alcotest.(check string) "asset_class" "us_option"
    (body |> member "asset_class" |> to_string);
  Alcotest.(check string) "qty" "1"
    (body |> member "qty" |> to_string)

let test_order_body_equity () =
  let inst = Future
    { underlying = "AAPL"
    ; expiry = Perpetual
    ; multiplier = 1
    ; tick_size_cents = 1
    ; exchange = Alpaca
    }
  in
  let order : order =
    { id = ""
    ; instrument = inst
    ; side = Sell
    ; price_cents = 15025
    ; quantity = 50
    ; filled_quantity = 0
    ; status = Pending
    ; created_at = Time_ns.now ()
    }
  in
  let body = Sibyl_exchange.Alpaca_client.order_body order in
  let open Yojson.Safe.Util in
  Alcotest.(check string) "symbol" "AAPL"
    (body |> member "symbol" |> to_string);
  Alcotest.(check string) "side" "sell"
    (body |> member "side" |> to_string);
  Alcotest.(check string) "asset_class" "us_equity"
    (body |> member "asset_class" |> to_string)

let test_order_body_limit_price () =
  let inst = Future
    { underlying = "AAPL"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Alpaca }
  in
  let order : order =
    { id = ""; instrument = inst; side = Buy
    ; price_cents = 15025; quantity = 10; filled_quantity = 0
    ; status = Pending; created_at = Time_ns.now () }
  in
  let body = Sibyl_exchange.Alpaca_client.order_body order in
  let open Yojson.Safe.Util in
  (* 15025 cents = $150.25 *)
  Alcotest.(check string) "limit_price" "150.25"
    (body |> member "limit_price" |> to_string)

(* ── Status parsing ────────────────────────── *)

let test_parse_status () =
  Alcotest.(check bool) "new → Pending" true
    (equal_order_status (Sibyl_exchange.Alpaca_client.parse_status "new") Pending);
  Alcotest.(check bool) "filled → Filled" true
    (equal_order_status (Sibyl_exchange.Alpaca_client.parse_status "filled") Filled);
  Alcotest.(check bool) "partially_filled → Partially_filled" true
    (equal_order_status (Sibyl_exchange.Alpaca_client.parse_status "partially_filled")
       Partially_filled);
  Alcotest.(check bool) "canceled → Cancelled" true
    (equal_order_status (Sibyl_exchange.Alpaca_client.parse_status "canceled") Cancelled);
  Alcotest.(check bool) "rejected → Rejected" true
    (equal_order_status (Sibyl_exchange.Alpaca_client.parse_status "rejected") Rejected)

(* ── Position instrument parsing ───────────── *)

let test_parse_option_position () =
  let json = Yojson.Safe.from_string {|{
    "symbol": "AAPL250620C00150000",
    "asset_class": "us_option",
    "qty": "5",
    "avg_entry_price": "3.50",
    "unrealized_pl": "125.00"
  }|} in
  match Sibyl_exchange.Alpaca_client.parse_position_instrument json with
  | Some (Option o) ->
    Alcotest.(check string) "underlying" "AAPL" o.underlying;
    Alcotest.(check bool) "call" true (equal_option_type o.option_type Call);
    Alcotest.(check int) "multiplier" 100 o.multiplier
  | _ -> Alcotest.fail "Expected Option from us_option position"

let test_parse_equity_position () =
  let json = Yojson.Safe.from_string {|{
    "symbol": "AAPL",
    "asset_class": "us_equity",
    "qty": "100",
    "avg_entry_price": "150.25",
    "unrealized_pl": "50.00"
  }|} in
  match Sibyl_exchange.Alpaca_client.parse_position_instrument json with
  | Some (Future f) ->
    Alcotest.(check string) "underlying" "AAPL" f.underlying;
    Alcotest.(check bool) "perpetual" true (equal_expiry f.expiry Perpetual);
    Alcotest.(check int) "multiplier" 1 f.multiplier
  | _ -> Alcotest.fail "Expected Future from us_equity position"

(* ── Exchange ID ───────────────────────────── *)

let test_exchange_id () =
  Alcotest.(check bool) "exchange_id is Alpaca" true
    (equal_exchange Sibyl_exchange.Alpaca_client.exchange_id Alpaca)

(* ── Test runner ───────────────────────────── *)

let () =
  Alcotest.run "Alpaca Client"
    [ ( "auth"
      , [ Alcotest.test_case "paper_url" `Quick test_auth_paper_url
        ; Alcotest.test_case "live_url" `Quick test_auth_live_url
        ; Alcotest.test_case "data_url" `Quick test_auth_data_url
        ; Alcotest.test_case "headers" `Quick test_auth_headers
        ] )
    ; ( "order_body"
      , [ Alcotest.test_case "option" `Quick test_order_body_option
        ; Alcotest.test_case "equity" `Quick test_order_body_equity
        ; Alcotest.test_case "limit_price" `Quick test_order_body_limit_price
        ] )
    ; ( "status"
      , [ Alcotest.test_case "parse" `Quick test_parse_status
        ] )
    ; ( "positions"
      , [ Alcotest.test_case "option_pos" `Quick test_parse_option_position
        ; Alcotest.test_case "equity_pos" `Quick test_parse_equity_position
        ] )
    ; ( "misc"
      , [ Alcotest.test_case "exchange_id" `Quick test_exchange_id
        ] )
    ]
