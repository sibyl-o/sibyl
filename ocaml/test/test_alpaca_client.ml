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
  (* asset_class removed — Alpaca rejects it for options orders *)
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
    (body |> member "side" |> to_string)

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

(* Regression: Alpaca paper accounts return fractional share qty like
   "19.123456". Int.of_string would raise, dropping the whole position list
   and silently zeroing n_equity_positions downstream. *)
let test_parse_position_fractional_qty () =
  let json = Yojson.Safe.from_string {|{
    "symbol": "AAPL",
    "asset_class": "us_equity",
    "qty": "19.123456",
    "avg_entry_price": "150.25",
    "unrealized_pl": "12.34"
  }|} in
  match Sibyl_exchange.Alpaca_client.parse_position json with
  | Some pos ->
    Alcotest.(check int) "rounds fractional qty" 19 pos.quantity;
    Alcotest.(check int) "avg_price_cents" 15025 pos.avg_price_cents;
    Alcotest.(check int) "unrealized_pnl_cents" 1234 pos.unrealized_pnl_cents
  | None -> Alcotest.fail "Expected Some position for us_equity"

let test_parse_position_rounds_up_half () =
  let json = Yojson.Safe.from_string {|{
    "symbol": "MSFT",
    "asset_class": "us_equity",
    "qty": "5.6",
    "avg_entry_price": "300.00",
    "unrealized_pl": "0.00"
  }|} in
  match Sibyl_exchange.Alpaca_client.parse_position json with
  | Some pos -> Alcotest.(check int) "5.6 rounds to 6" 6 pos.quantity
  | None -> Alcotest.fail "Expected Some position"

let test_parse_position_negative_fractional () =
  let json = Yojson.Safe.from_string {|{
    "symbol": "TSLA",
    "asset_class": "us_equity",
    "qty": "-3.4",
    "avg_entry_price": "200.00",
    "unrealized_pl": "0.00"
  }|} in
  match Sibyl_exchange.Alpaca_client.parse_position json with
  | Some pos -> Alcotest.(check int) "short fractional" (-3) pos.quantity
  | None -> Alcotest.fail "Expected Some position"

let test_parse_position_whole_option_qty () =
  let json = Yojson.Safe.from_string {|{
    "symbol": "AAPL250620C00150000",
    "asset_class": "us_option",
    "qty": "5",
    "avg_entry_price": "3.50",
    "unrealized_pl": "125.00"
  }|} in
  match Sibyl_exchange.Alpaca_client.parse_position json with
  | Some pos -> Alcotest.(check int) "option whole qty" 5 pos.quantity
  | None -> Alcotest.fail "Expected Some position for us_option"

(* ── Lossless position rows (#1848) ────────────
   [parse_position] returns None when the OCC symbol will not parse, and the
   old [get_positions_with_class] dropped such a row through [List.filter_map].
   That is right for a trading consumer (there is no instrument to act on) and
   exactly wrong for the STARTUP GUARD, which was then handed an empty list and
   read it as proof of a clean account — clearing a kill-latch over a position
   it could not even parse. [parse_position_row] keeps the row. *)

(* A real Alpaca /v2/positions row whose OCC symbol is too short to parse:
   parse_occ_symbol requires >= 16 chars (ticker + YYMMDD + C/P + 8-digit
   strike). "AAPL260904P" is 11. *)
let unparseable_option_row = {|{
    "symbol": "AAPL260904P",
    "asset_class": "us_option",
    "qty": "-2",
    "avg_entry_price": "21.00",
    "unrealized_pl": "-40.00"
  }|}

let test_parse_position_drops_unparseable_option () =
  (* The precondition: the instrument genuinely does not parse. If this ever
     starts returning Some, the row-keeping test below stops proving anything. *)
  Alcotest.(check bool) "unparseable OCC symbol -> None" true
    (Option.is_none
       (Sibyl_exchange.Alpaca_client.parse_position
          (Yojson.Safe.from_string unparseable_option_row)))

let test_position_row_keeps_unparseable_option () =
  let pos, ac =
    Sibyl_exchange.Alpaca_client.parse_position_row
      (Yojson.Safe.from_string unparseable_option_row)
  in
  Alcotest.(check bool) "position slot is None" true (Option.is_none pos);
  Alcotest.(check (option string)) "asset_class survives" (Some "us_option") ac

let test_position_row_keeps_the_parsed_ones_too () =
  let pos, ac =
    Sibyl_exchange.Alpaca_client.parse_position_row
      (Yojson.Safe.from_string
         {|{"symbol": "AAPL250620C00150000", "asset_class": "us_option",
            "qty": "5", "avg_entry_price": "3.50", "unrealized_pl": "125.00"}|})
  in
  Alcotest.(check bool) "position parsed" true (Option.is_some pos);
  Alcotest.(check (option string)) "asset_class" (Some "us_option") ac

(* The lossy view is still lossy — [keep_parsed_rows] is what every trading
   consumer gets, and it still drops the row. The two views must DIFFER here;
   if they ever agree, the guard has lost its evidence. *)
let test_keep_parsed_rows_still_drops_it () =
  let rows =
    [ Sibyl_exchange.Alpaca_client.parse_position_row
        (Yojson.Safe.from_string unparseable_option_row)
    ]
  in
  Alcotest.(check int) "raw rows" 1 (List.length rows);
  Alcotest.(check int) "parsed view drops it" 0
    (List.length (Sibyl_exchange.Alpaca_client.keep_parsed_rows rows));
  (* and the guard's evidence keeps it, so an unparseable option still counts *)
  Alcotest.(check bool) "evidence counts it as managed" true
    (match Sibyl_trading.Preflight.evidence_of_position_rows (Ok rows) with
     | `Verified acs -> List.exists acs ~f:Sibyl_trading.Preflight.manages_asset_class
     | `Unavailable _ -> false)

(* A malformed [asset_class] (a JSON int, not a string or null) makes
   [to_string_option] raise. Panel round 2 split on whether the lossless row
   shape introduced that: one leg argued the old [parse_position_with_class]
   "never reads asset_class if the instrument fails", so a row like this used
   to be DROPPED while it now fails the whole read.

   It does not, and this pins why: [parse_position_instrument] — untouched by
   this change — reads [asset_class] unconditionally, before it decides
   anything, so [parse_position] raises on such a row too. Both the old and the
   new path therefore surface it as a Fatal read error inside the same [try].
   Fail-closed either way: the evidence becomes Unavailable and the latch
   stands. *)
let malformed_asset_class_row = {|{
    "symbol": "AAPL260904P",
    "asset_class": 123,
    "qty": "-2",
    "avg_entry_price": "21.00",
    "unrealized_pl": "-40.00"
  }|}

let raises f =
  try
    ignore (f ());
    false
  with _ -> true

let test_malformed_asset_class_raises_in_the_preexisting_parser () =
  Alcotest.(check bool) "parse_position (unchanged) raises" true
    (raises (fun () ->
       Sibyl_exchange.Alpaca_client.parse_position
         (Yojson.Safe.from_string malformed_asset_class_row)))

let test_malformed_asset_class_raises_in_the_row_parser_too () =
  Alcotest.(check bool) "parse_position_row raises the same way" true
    (raises (fun () ->
       Sibyl_exchange.Alpaca_client.parse_position_row
         (Yojson.Safe.from_string malformed_asset_class_row)))

(* A realistic /v2/positions array: the equities sleeve's stock, one option the
   engine can parse, and one it cannot. The mapping must return THREE rows —
   the count is the property the startup guard rests on. *)
let mixed_positions_payload = {|[
    {"symbol": "NVDA", "asset_class": "us_equity",
     "qty": "3", "avg_entry_price": "192.00", "unrealized_pl": "12.00"},
    {"symbol": "AAPL250620C00150000", "asset_class": "us_option",
     "qty": "5", "avg_entry_price": "3.50", "unrealized_pl": "125.00"},
    {"symbol": "AAPL260904P", "asset_class": "us_option",
     "qty": "-2", "avg_entry_price": "21.00", "unrealized_pl": "-40.00"}
  ]|}

let test_position_rows_of_json_is_lossless () =
  let json = Yojson.Safe.from_string mixed_positions_payload in
  let rows = Sibyl_exchange.Alpaca_client.position_rows_of_json json in
  Alcotest.(check int) "one row per broker row" 3 (List.length rows);
  Alcotest.(check (list (option string))) "every asset_class survives"
    [ Some "us_equity"; Some "us_option"; Some "us_option" ]
    (List.map rows ~f:snd);
  (* the lossy view drops the unparseable one — the two views must differ *)
  Alcotest.(check int) "lossy view drops one" 2
    (List.length (Sibyl_exchange.Alpaca_client.keep_parsed_rows rows))

(* End to end over that payload: the account holds an option this engine cannot
   parse, so a restored startup latch must be HELD, not cleared. Before the
   lossless row shape the guard saw only the parseable rows. *)
let test_unparseable_option_in_payload_holds_the_latch () =
  let rows =
    Sibyl_exchange.Alpaca_client.position_rows_of_json
      (Yojson.Safe.from_string
         {|[{"symbol": "AAPL260904P", "asset_class": "us_option",
             "qty": "-2", "avg_entry_price": "21.00", "unrealized_pl": "-40.00"}]|})
  in
  Alcotest.(check int) "row kept" 1 (List.length rows);
  Alcotest.(check int) "but nothing parseable" 0
    (List.length (Sibyl_exchange.Alpaca_client.keep_parsed_rows rows));
  let decision =
    Sibyl_trading.Preflight.stale_latch_decision
      ~restored_reason:(Some "pre-flight: 2 unaccounted startup positions")
      ~positions:(Sibyl_trading.Preflight.evidence_of_position_rows (Ok rows))
  in
  Alcotest.(check bool) "latch HELD on an unparseable option" true
    (match decision with `Hold _ -> true | `Clear _ -> false)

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
        ; Alcotest.test_case "fractional_qty" `Quick
            test_parse_position_fractional_qty
        ; Alcotest.test_case "rounds_half_up" `Quick
            test_parse_position_rounds_up_half
        ; Alcotest.test_case "negative_fractional" `Quick
            test_parse_position_negative_fractional
        ; Alcotest.test_case "option_whole_qty" `Quick
            test_parse_position_whole_option_qty
        ] )
    ; ( "lossless_rows"
      , [ Alcotest.test_case "parse_position_drops_unparseable" `Quick
            test_parse_position_drops_unparseable_option
        ; Alcotest.test_case "row_keeps_unparseable" `Quick
            test_position_row_keeps_unparseable_option
        ; Alcotest.test_case "row_keeps_parsed" `Quick
            test_position_row_keeps_the_parsed_ones_too
        ; Alcotest.test_case "lossy_view_still_drops" `Quick
            test_keep_parsed_rows_still_drops_it
        ; Alcotest.test_case "malformed_class_raises_preexisting" `Quick
            test_malformed_asset_class_raises_in_the_preexisting_parser
        ; Alcotest.test_case "malformed_class_raises_in_row_parser" `Quick
            test_malformed_asset_class_raises_in_the_row_parser_too
        ; Alcotest.test_case "rows_of_json_lossless" `Quick
            test_position_rows_of_json_is_lossless
        ; Alcotest.test_case "unparseable_option_holds_latch" `Quick
            test_unparseable_option_in_payload_holds_the_latch
        ] )
    ; ( "misc"
      , [ Alcotest.test_case "exchange_id" `Quick test_exchange_id
        ] )
    ]
