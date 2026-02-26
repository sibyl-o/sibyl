(** Tests for Deribit instrument name parser. *)

open Sibyl_contract.Instrument

(* ── Perpetuals ──────────────────────────────── *)

let test_parse_perpetual () =
  match Sibyl_exchange.Deribit.parse_instrument_name "BTC-PERPETUAL" with
  | Some (Future f) ->
    Alcotest.(check string) "underlying" "BTC" f.underlying;
    Alcotest.(check bool) "perpetual" true
      (equal_expiry f.expiry Perpetual)
  | _ -> Alcotest.fail "Expected Future perpetual"

let test_parse_eth_perpetual () =
  match Sibyl_exchange.Deribit.parse_instrument_name "ETH-PERPETUAL" with
  | Some (Future f) ->
    Alcotest.(check string) "underlying" "ETH" f.underlying
  | _ -> Alcotest.fail "Expected Future perpetual"

(* ── Options (Deribit dDMMMYY format) ────────── *)

let test_parse_option_call_deribit () =
  match Sibyl_exchange.Deribit.parse_instrument_name "BTC-28MAR26-100000-C" with
  | Some (Option o) ->
    Alcotest.(check string) "underlying" "BTC" o.underlying;
    Alcotest.(check int) "strike" 10_000_000 o.strike_cents;
    Alcotest.(check bool) "call" true (equal_option_type o.option_type Call);
    Alcotest.(check bool) "european" true (equal_option_style o.style European);
    Alcotest.(check string) "expiry" "2026-03-28" (Core.Date.to_string o.expiry)
  | _ -> Alcotest.fail "Expected Option call"

let test_parse_option_put_deribit () =
  match Sibyl_exchange.Deribit.parse_instrument_name "ETH-28MAR26-5000-P" with
  | Some (Option o) ->
    Alcotest.(check string) "underlying" "ETH" o.underlying;
    Alcotest.(check int) "strike" 500_000 o.strike_cents;
    Alcotest.(check bool) "put" true (equal_option_type o.option_type Put)
  | _ -> Alcotest.fail "Expected Option put"

(* ── Options (ISO 8601 format — backwards compat) ── *)

let test_parse_option_call_iso () =
  match Sibyl_exchange.Deribit.parse_instrument_name "BTC-20260328-100000-C" with
  | Some (Option o) ->
    Alcotest.(check int) "strike" 10_000_000 o.strike_cents;
    Alcotest.(check string) "expiry" "2026-03-28" (Core.Date.to_string o.expiry)
  | _ -> Alcotest.fail "Expected Option call (ISO format)"

(* ── Dated futures ───────────────────────────── *)

let test_parse_dated_future_deribit () =
  match Sibyl_exchange.Deribit.parse_instrument_name "BTC-28MAR26" with
  | Some (Future f) ->
    Alcotest.(check string) "underlying" "BTC" f.underlying;
    (match f.expiry with
     | Fixed d -> Alcotest.(check string) "expiry" "2026-03-28" (Core.Date.to_string d)
     | Perpetual -> Alcotest.fail "Expected Fixed expiry")
  | _ -> Alcotest.fail "Expected dated Future"

let test_parse_dated_future_iso () =
  match Sibyl_exchange.Deribit.parse_instrument_name "BTC-20260328" with
  | Some (Future f) ->
    (match f.expiry with
     | Fixed _ -> ()
     | Perpetual -> Alcotest.fail "Expected Fixed expiry")
  | _ -> Alcotest.fail "Expected dated Future (ISO)"

(* ── Single-digit day ────────────────────────── *)

let test_parse_single_digit_day () =
  match Sibyl_exchange.Deribit.parse_instrument_name "BTC-3JAN26-50000-C" with
  | Some (Option o) ->
    Alcotest.(check string) "expiry" "2026-01-03" (Core.Date.to_string o.expiry)
  | _ -> Alcotest.fail "Expected Option with single-digit day"

(* ── Invalid inputs ──────────────────────────── *)

let test_parse_invalid () =
  Alcotest.(check bool) "empty" true
    (Option.is_none (Sibyl_exchange.Deribit.parse_instrument_name ""));
  Alcotest.(check bool) "garbage" true
    (Option.is_none (Sibyl_exchange.Deribit.parse_instrument_name "not-an-instrument"));
  Alcotest.(check bool) "bad option type" true
    (Option.is_none (Sibyl_exchange.Deribit.parse_instrument_name "BTC-28MAR26-100000-X"));
  Alcotest.(check bool) "bad month" true
    (Option.is_none (Sibyl_exchange.Deribit.parse_instrument_name "BTC-28XXX26-100000-C"))

(* ── Runner ──────────────────────────────────── *)

let () =
  Alcotest.run
    "deribit_parser"
    [ ( "perpetuals"
      , [ Alcotest.test_case "btc" `Quick test_parse_perpetual
        ; Alcotest.test_case "eth" `Quick test_parse_eth_perpetual
        ] )
    ; ( "options"
      , [ Alcotest.test_case "call_deribit" `Quick test_parse_option_call_deribit
        ; Alcotest.test_case "put_deribit" `Quick test_parse_option_put_deribit
        ; Alcotest.test_case "call_iso" `Quick test_parse_option_call_iso
        ; Alcotest.test_case "single_digit_day" `Quick test_parse_single_digit_day
        ] )
    ; ( "futures"
      , [ Alcotest.test_case "dated_deribit" `Quick test_parse_dated_future_deribit
        ; Alcotest.test_case "dated_iso" `Quick test_parse_dated_future_iso
        ] )
    ; ( "invalid"
      , [ Alcotest.test_case "invalid" `Quick test_parse_invalid
        ] )
    ]
