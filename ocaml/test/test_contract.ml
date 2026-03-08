(** Tests for contract algebra — instrument types, serialization, utilities. *)

open Sibyl_contract.Instrument

(* ── Helpers ─────────────────────────────────── *)

let sample_option () =
  Option
    { underlying = "BTC"
    ; strike_cents = 100_000_00
    ; option_type = Call
    ; style = European
    ; expiry = Core.Date.of_string "2026-03-28"
    ; multiplier = 1
    ; exchange = Deribit
    }

let sample_future () =
  Future
    { underlying = "BTC"
    ; expiry = Perpetual
    ; multiplier = 1
    ; tick_size_cents = 1
    ; exchange = Deribit
    }

let sample_binary () =
  Binary { contract_id = "KXBTC-26FEB25-T100000"; domain = "crypto"; exchange = Kalshi }

(* ── Instrument JSON round-trip ──────────────── *)

let test_option_json_roundtrip () =
  let inst = sample_option () in
  let json = yojson_of_instrument inst in
  let inst2 = instrument_of_yojson json in
  Alcotest.(check bool) "option round-trip" true (equal_instrument inst inst2)

let test_future_json_roundtrip () =
  let inst = sample_future () in
  let json = yojson_of_instrument inst in
  let inst2 = instrument_of_yojson json in
  Alcotest.(check bool) "future round-trip" true (equal_instrument inst inst2)

let test_binary_json_roundtrip () =
  let inst = sample_binary () in
  let json = yojson_of_instrument inst in
  let inst2 = instrument_of_yojson json in
  Alcotest.(check bool) "binary round-trip" true (equal_instrument inst inst2)

(* ── Utility functions ───────────────────────── *)

let test_underlying_of () =
  Alcotest.(check string) "option underlying" "BTC" (underlying_of (sample_option ()));
  Alcotest.(check string) "future underlying" "BTC" (underlying_of (sample_future ()));
  Alcotest.(check string)
    "binary underlying"
    "KXBTC-26FEB25-T100000"
    (underlying_of (sample_binary ()))

let test_exchange_of () =
  let check_exch inst expected msg =
    match exchange_of inst, expected with
    | Some e, Some exp ->
      Alcotest.(check bool) msg true (equal_exchange e exp)
    | None, None ->
      Alcotest.(check bool) msg true true
    | _ -> Alcotest.fail msg
  in
  check_exch (sample_option ()) (Some Deribit) "option exchange";
  check_exch (sample_future ()) (Some Deribit) "future exchange";
  check_exch (sample_binary ()) (Some Kalshi) "binary exchange"

let test_is_derivative () =
  Alcotest.(check bool) "option is derivative" true (is_derivative (sample_option ()));
  Alcotest.(check bool) "future is derivative" true (is_derivative (sample_future ()));
  Alcotest.(check bool) "binary not derivative" false (is_derivative (sample_binary ()))

let test_instrument_to_string () =
  let opt_str = instrument_to_string (sample_option ()) in
  Alcotest.(check bool) "option string non-empty" true (String.length opt_str > 0);
  let fut_str = instrument_to_string (sample_future ()) in
  Alcotest.(check string) "perp string" "BTC-PERP" fut_str;
  let bin_str = instrument_to_string (sample_binary ()) in
  Alcotest.(check bool) "binary string non-empty" true (String.length bin_str > 0)

let test_side_sign () =
  Alcotest.(check int) "buy sign" 1 (side_sign Buy);
  Alcotest.(check int) "sell sign" (-1) (side_sign Sell)

let test_opposite_side () =
  Alcotest.(check bool) "buy opposite" true (equal_side (opposite_side Buy) Sell);
  Alcotest.(check bool) "sell opposite" true (equal_side (opposite_side Sell) Buy)

let test_mid_price () =
  let ob =
    { instrument = sample_future ()
    ; bids = [ { price_cents = 9500; quantity = 10 } ]
    ; asks = [ { price_cents = 10500; quantity = 10 } ]
    ; timestamp = Core.Time_ns.now ()
    }
  in
  Alcotest.(check (option int)) "mid price" (Some 10000) (mid_price_cents ob)

let test_spread () =
  let ob =
    { instrument = sample_future ()
    ; bids = [ { price_cents = 9500; quantity = 10 } ]
    ; asks = [ { price_cents = 10500; quantity = 10 } ]
    ; timestamp = Core.Time_ns.now ()
    }
  in
  Alcotest.(check (option int)) "spread" (Some 1000) (spread_cents ob)

let test_empty_orderbook () =
  let ob =
    { instrument = sample_future ()
    ; bids = []
    ; asks = []
    ; timestamp = Core.Time_ns.now ()
    }
  in
  Alcotest.(check (option int)) "empty mid" None (mid_price_cents ob);
  Alcotest.(check (option int)) "empty spread" None (spread_cents ob)

(* ── Order status JSON round-trip ────────────── *)

let test_order_status_roundtrip () =
  let statuses = [ Pending; Open; Filled; Partially_filled; Cancelled; Rejected ] in
  List.iter
    (fun s ->
      let json = yojson_of_order_status s in
      let s2 = order_status_of_yojson json in
      Alcotest.(check bool) "status round-trip" true (equal_order_status s s2))
    statuses

(* ── Test runner ─────────────────────────────── *)

let () =
  Alcotest.run
    "contract"
    [ ( "json_roundtrip"
      , [ Alcotest.test_case "option" `Quick test_option_json_roundtrip
        ; Alcotest.test_case "future" `Quick test_future_json_roundtrip
        ; Alcotest.test_case "binary" `Quick test_binary_json_roundtrip
        ; Alcotest.test_case "order_status" `Quick test_order_status_roundtrip
        ] )
    ; ( "utilities"
      , [ Alcotest.test_case "underlying_of" `Quick test_underlying_of
        ; Alcotest.test_case "exchange_of" `Quick test_exchange_of
        ; Alcotest.test_case "is_derivative" `Quick test_is_derivative
        ; Alcotest.test_case "to_string" `Quick test_instrument_to_string
        ; Alcotest.test_case "side_sign" `Quick test_side_sign
        ; Alcotest.test_case "opposite_side" `Quick test_opposite_side
        ; Alcotest.test_case "mid_price" `Quick test_mid_price
        ; Alcotest.test_case "spread" `Quick test_spread
        ; Alcotest.test_case "empty_orderbook" `Quick test_empty_orderbook
        ] )
    ]
