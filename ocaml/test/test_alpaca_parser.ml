(** Tests for Alpaca OCC symbol parser. *)

open Sibyl_contract.Instrument

(* ── OCC symbol detection ──────────────────── *)

let test_is_occ_basic () =
  Alcotest.(check bool) "AAPL call" true
    (Sibyl_exchange.Alpaca.is_occ_symbol "AAPL250620C00150000");
  Alcotest.(check bool) "SPY put" true
    (Sibyl_exchange.Alpaca.is_occ_symbol "SPY250620P00450000");
  Alcotest.(check bool) "plain ticker" false
    (Sibyl_exchange.Alpaca.is_occ_symbol "AAPL");
  Alcotest.(check bool) "too short" false
    (Sibyl_exchange.Alpaca.is_occ_symbol "A250620C001500");
  Alcotest.(check bool) "1-char ticker" true
    (Sibyl_exchange.Alpaca.is_occ_symbol "A250620C00150000")

let test_is_occ_edge_cases () =
  Alcotest.(check bool) "empty" false
    (Sibyl_exchange.Alpaca.is_occ_symbol "");
  Alcotest.(check bool) "bad type char" false
    (Sibyl_exchange.Alpaca.is_occ_symbol "AAPL250620X00150000");
  Alcotest.(check bool) "6-char ticker" true
    (Sibyl_exchange.Alpaca.is_occ_symbol "GOOGLL250620C00150000")

(* ── OCC parsing ───────────────────────────── *)

let test_parse_aapl_call () =
  match Sibyl_exchange.Alpaca.parse_occ_symbol "AAPL250620C00150000" with
  | Some (Option o) ->
    Alcotest.(check string) "underlying" "AAPL" o.underlying;
    Alcotest.(check int) "strike" 15_000 o.strike_cents;
    Alcotest.(check bool) "call" true (equal_option_type o.option_type Call);
    Alcotest.(check bool) "american" true (equal_option_style o.style American);
    Alcotest.(check int) "multiplier" 100 o.multiplier;
    Alcotest.(check bool) "alpaca" true (equal_exchange o.exchange Alpaca);
    Alcotest.(check string) "expiry" "2025-06-20" (Core.Date.to_string o.expiry)
  | _ -> Alcotest.fail "Expected Option call"

let test_parse_spy_put () =
  match Sibyl_exchange.Alpaca.parse_occ_symbol "SPY250620P00450000" with
  | Some (Option o) ->
    Alcotest.(check string) "underlying" "SPY" o.underlying;
    Alcotest.(check int) "strike" 45_000 o.strike_cents;
    Alcotest.(check bool) "put" true (equal_option_type o.option_type Put);
    Alcotest.(check string) "expiry" "2025-06-20" (Core.Date.to_string o.expiry)
  | _ -> Alcotest.fail "Expected Option put"

let test_parse_low_strike () =
  (* $5 strike → 00005000 in OCC *)
  match Sibyl_exchange.Alpaca.parse_occ_symbol "F260115C00005000" with
  | Some (Option o) ->
    Alcotest.(check string) "underlying" "F" o.underlying;
    Alcotest.(check int) "strike" 500 o.strike_cents;
    Alcotest.(check string) "expiry" "2026-01-15" (Core.Date.to_string o.expiry)
  | _ -> Alcotest.fail "Expected Option"

let test_parse_high_strike () =
  (* $999.99 → 00999990 in OCC *)
  match Sibyl_exchange.Alpaca.parse_occ_symbol "AMZN251219C00999990" with
  | Some (Option o) ->
    Alcotest.(check int) "strike" 99_999 o.strike_cents
  | _ -> Alcotest.fail "Expected Option"

let test_parse_invalid_too_short () =
  Alcotest.(check bool) "too short"
    true (Option.is_none (Sibyl_exchange.Alpaca.parse_occ_symbol "AAPL"))

let test_parse_invalid_bad_date () =
  Alcotest.(check bool) "bad date"
    true (Option.is_none (Sibyl_exchange.Alpaca.parse_occ_symbol "AAPL259920C00150000"))

(* ── OCC formatting ────────────────────────── *)

let test_format_roundtrip () =
  let spec =
    { underlying = "AAPL"
    ; strike_cents = 15_000
    ; option_type = Call
    ; style = American
    ; expiry = Core.Date.of_string "2025-06-20"
    ; multiplier = 100
    ; exchange = Alpaca
    }
  in
  let occ = Sibyl_exchange.Alpaca.occ_symbol_of_option spec in
  Alcotest.(check string) "formatted" "AAPL250620C00150000" occ;
  (* Roundtrip: format → parse → compare *)
  match Sibyl_exchange.Alpaca.parse_occ_symbol occ with
  | Some (Option o2) ->
    Alcotest.(check string) "rt underlying" "AAPL" o2.underlying;
    Alcotest.(check int) "rt strike" 15_000 o2.strike_cents
  | _ -> Alcotest.fail "Roundtrip failed"

let test_format_put () =
  let spec =
    { underlying = "SPY"
    ; strike_cents = 45_000
    ; option_type = Put
    ; style = American
    ; expiry = Core.Date.of_string "2025-06-20"
    ; multiplier = 100
    ; exchange = Alpaca
    }
  in
  let occ = Sibyl_exchange.Alpaca.occ_symbol_of_option spec in
  Alcotest.(check string) "formatted" "SPY250620P00450000" occ

(* ── Equity ticker parsing ─────────────────── *)

let test_equity_ticker () =
  match Sibyl_exchange.Alpaca.parse_equity_ticker "AAPL" with
  | Future f ->
    Alcotest.(check string) "underlying" "AAPL" f.underlying;
    Alcotest.(check bool) "perpetual" true (equal_expiry f.expiry Perpetual);
    Alcotest.(check int) "multiplier" 1 f.multiplier;
    Alcotest.(check bool) "alpaca" true (equal_exchange f.exchange Alpaca)
  | _ -> Alcotest.fail "Expected Future"

let test_equity_ticker_lowercase () =
  match Sibyl_exchange.Alpaca.parse_equity_ticker "aapl" with
  | Future f ->
    Alcotest.(check string) "uppercased" "AAPL" f.underlying
  | _ -> Alcotest.fail "Expected Future"

(* ── parse_instrument_name dispatch ────────── *)

let test_dispatch_occ () =
  match Sibyl_exchange.Alpaca.parse_instrument_name "AAPL250620C00150000" with
  | Some (Option _) -> ()
  | _ -> Alcotest.fail "Expected Option from OCC dispatch"

let test_dispatch_equity () =
  match Sibyl_exchange.Alpaca.parse_instrument_name "AAPL" with
  | Some (Future _) -> ()
  | _ -> Alcotest.fail "Expected Future from equity dispatch"

(* ── Test runner ───────────────────────────── *)

let () =
  Alcotest.run "Alpaca OCC Parser"
    [ ( "is_occ"
      , [ Alcotest.test_case "basic" `Quick test_is_occ_basic
        ; Alcotest.test_case "edge_cases" `Quick test_is_occ_edge_cases
        ] )
    ; ( "parse"
      , [ Alcotest.test_case "aapl_call" `Quick test_parse_aapl_call
        ; Alcotest.test_case "spy_put" `Quick test_parse_spy_put
        ; Alcotest.test_case "low_strike" `Quick test_parse_low_strike
        ; Alcotest.test_case "high_strike" `Quick test_parse_high_strike
        ; Alcotest.test_case "invalid_short" `Quick test_parse_invalid_too_short
        ; Alcotest.test_case "invalid_date" `Quick test_parse_invalid_bad_date
        ] )
    ; ( "format"
      , [ Alcotest.test_case "roundtrip" `Quick test_format_roundtrip
        ; Alcotest.test_case "put" `Quick test_format_put
        ] )
    ; ( "equity"
      , [ Alcotest.test_case "ticker" `Quick test_equity_ticker
        ; Alcotest.test_case "lowercase" `Quick test_equity_ticker_lowercase
        ] )
    ; ( "dispatch"
      , [ Alcotest.test_case "occ" `Quick test_dispatch_occ
        ; Alcotest.test_case "equity" `Quick test_dispatch_equity
        ] )
    ]
