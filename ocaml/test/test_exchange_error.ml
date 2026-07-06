(** Tests for exchange error classification and tagging. *)

open! Core

(* ── RPC code classification ─────────────────── *)

let test_classify_rate_limit () =
  let cat = Sibyl_exchange.Exchange_error.classify_rpc_code 13004 in
  Alcotest.(check bool) "rate limit → retriable" true
    (Sibyl_exchange.Exchange_error.equal_category cat Retriable)

let test_classify_rate_limit_10028 () =
  let cat = Sibyl_exchange.Exchange_error.classify_rpc_code 10028 in
  Alcotest.(check bool) "10028 → retriable" true
    (Sibyl_exchange.Exchange_error.equal_category cat Retriable)

let test_classify_invalid_params () =
  let cat = Sibyl_exchange.Exchange_error.classify_rpc_code (-32602) in
  Alcotest.(check bool) "invalid params → fatal" true
    (Sibyl_exchange.Exchange_error.equal_category cat Fatal)

let test_classify_invalid_request () =
  let cat = Sibyl_exchange.Exchange_error.classify_rpc_code (-32600) in
  Alcotest.(check bool) "invalid request → fatal" true
    (Sibyl_exchange.Exchange_error.equal_category cat Fatal)

let test_classify_not_auth_13009 () =
  let cat = Sibyl_exchange.Exchange_error.classify_rpc_code 13009 in
  Alcotest.(check bool) "13009 → auth_failed" true
    (Sibyl_exchange.Exchange_error.equal_category cat Auth_failed)

let test_classify_not_auth_13010 () =
  let cat = Sibyl_exchange.Exchange_error.classify_rpc_code 13010 in
  Alcotest.(check bool) "13010 → auth_failed" true
    (Sibyl_exchange.Exchange_error.equal_category cat Auth_failed)

let test_classify_exchange_specific () =
  let cat = Sibyl_exchange.Exchange_error.classify_rpc_code 10050 in
  Alcotest.(check bool) "exchange 10xxx → fatal" true
    (Sibyl_exchange.Exchange_error.equal_category cat Fatal)

(* ── String classification ───────────────────── *)

let test_classify_timeout_string () =
  let cat = Sibyl_exchange.Exchange_error.classify_string "Timeout: public/get_order_book (id=42)" in
  Alcotest.(check bool) "timeout → retriable" true
    (Sibyl_exchange.Exchange_error.equal_category cat Retriable)

let test_classify_not_connected () =
  let cat = Sibyl_exchange.Exchange_error.classify_string "Not connected" in
  Alcotest.(check bool) "not connected → retriable" true
    (Sibyl_exchange.Exchange_error.equal_category cat Retriable)

let test_classify_write_pipe_closed () =
  let cat = Sibyl_exchange.Exchange_error.classify_string "Write pipe closed" in
  Alcotest.(check bool) "write pipe → retriable" true
    (Sibyl_exchange.Exchange_error.equal_category cat Retriable)

let test_classify_auth_string () =
  let cat = Sibyl_exchange.Exchange_error.classify_string "Not authenticated" in
  Alcotest.(check bool) "not auth → auth_failed" true
    (Sibyl_exchange.Exchange_error.equal_category cat Auth_failed)

let test_classify_unknown_fatal () =
  let cat = Sibyl_exchange.Exchange_error.classify_string "Something weird happened" in
  Alcotest.(check bool) "unknown → fatal" true
    (Sibyl_exchange.Exchange_error.equal_category cat Fatal)

(* ── Tagging ─────────────────────────────────── *)

let test_tag_roundtrip () =
  let tagged = Sibyl_exchange.Exchange_error.tag Retriable "connection dropped" in
  let parsed = Sibyl_exchange.Exchange_error.parse_tag tagged in
  Alcotest.(check bool) "roundtrip retriable" true
    (match parsed with Some Retriable -> true | _ -> false)

let test_tag_roundtrip_fatal () =
  let tagged = Sibyl_exchange.Exchange_error.tag Fatal "bad request" in
  let parsed = Sibyl_exchange.Exchange_error.parse_tag tagged in
  Alcotest.(check bool) "roundtrip fatal" true
    (match parsed with Some Fatal -> true | _ -> false)

let test_tag_roundtrip_auth () =
  let tagged = Sibyl_exchange.Exchange_error.tag Auth_failed "token expired" in
  let parsed = Sibyl_exchange.Exchange_error.parse_tag tagged in
  Alcotest.(check bool) "roundtrip auth" true
    (match parsed with Some Auth_failed -> true | _ -> false)

let test_tag_format () =
  let tagged = Sibyl_exchange.Exchange_error.tag Fatal "err" in
  Alcotest.(check string) "format" "[FATAL] err" tagged

let test_tag_format_retriable () =
  let tagged = Sibyl_exchange.Exchange_error.tag Retriable "timeout" in
  Alcotest.(check string) "format" "[RETRIABLE] timeout" tagged

let test_is_retriable () =
  Alcotest.(check bool) "tagged retriable" true
    (Sibyl_exchange.Exchange_error.is_retriable "[RETRIABLE] timeout");
  Alcotest.(check bool) "tagged fatal" false
    (Sibyl_exchange.Exchange_error.is_retriable "[FATAL] bad");
  Alcotest.(check bool) "untagged" false
    (Sibyl_exchange.Exchange_error.is_retriable "plain error")

let test_parse_untagged () =
  let parsed = Sibyl_exchange.Exchange_error.parse_tag "no prefix here" in
  Alcotest.(check bool) "untagged → None" true (Option.is_none parsed)

(* ── Insufficient-funds classifier ────────────── *)

let test_insufficient_funds_alpaca () =
  Alcotest.(check bool) "alpaca insufficient buying power → true" true
    (Sibyl_exchange.Exchange_error.is_insufficient_funds
       "[AUTH_FAILED] Alpaca 403 ... insufficient options buying power ...")

let test_insufficient_funds_not_auth_failed () =
  Alcotest.(check bool) "not authenticated → false" false
    (Sibyl_exchange.Exchange_error.is_insufficient_funds "[AUTH_FAILED] Not authenticated")

let test_insufficient_funds_not_retriable () =
  Alcotest.(check bool) "timeout → false" false
    (Sibyl_exchange.Exchange_error.is_insufficient_funds "[RETRIABLE] Timeout")

let test_insufficient_funds_bare_phrase () =
  Alcotest.(check bool) "insufficient options buying power (bare) → true" true
    (Sibyl_exchange.Exchange_error.is_insufficient_funds
       "insufficient options buying power")

(* The verbatim dx-paper error line from the 2026-07 gmk incident this
   predicate exists to catch — locks the classifier against real evidence. *)
let test_insufficient_funds_full_incident_line () =
  let line =
    "KILLED: [AUTH_FAILED] Alpaca 403 Forbidden: {\"code\":40310000,\
     \"message\":\"insufficient options buying power for cash-secured put \
     (required: 28490.01, available: 0)\",\"options_buying_power\":\"0\"}"
  in
  Alcotest.(check bool) "full incident line → true" true
    (Sibyl_exchange.Exchange_error.is_insufficient_funds line)

(* ── FIX 1 (panel review): bare "funds" disjunct dropped — these must NOT
   be exempted, so they still flow to [record_error]. ──────────────── *)

let test_insufficient_funds_margin_call_not_exempted () =
  Alcotest.(check bool) "margin call: insufficient funds available → false" false
    (Sibyl_exchange.Exchange_error.is_insufficient_funds
       "margin call: insufficient funds available")

let test_insufficient_funds_market_data_not_exempted () =
  Alcotest.(check bool) "insufficient market data → false" false
    (Sibyl_exchange.Exchange_error.is_insufficient_funds "insufficient market data")

let test_insufficient_funds_permissions_not_exempted () =
  Alcotest.(check bool) "insufficient permissions to access funds endpoint → false" false
    (Sibyl_exchange.Exchange_error.is_insufficient_funds
       "insufficient permissions to access funds endpoint")

(* ── Runner ──────────────────────────────────── *)

let () =
  Alcotest.run
    "exchange_error"
    [ ( "rpc_code"
      , [ Alcotest.test_case "rate_limit" `Quick test_classify_rate_limit
        ; Alcotest.test_case "rate_limit_10028" `Quick test_classify_rate_limit_10028
        ; Alcotest.test_case "invalid_params" `Quick test_classify_invalid_params
        ; Alcotest.test_case "invalid_request" `Quick test_classify_invalid_request
        ; Alcotest.test_case "auth_13009" `Quick test_classify_not_auth_13009
        ; Alcotest.test_case "auth_13010" `Quick test_classify_not_auth_13010
        ; Alcotest.test_case "exchange_specific" `Quick test_classify_exchange_specific
        ] )
    ; ( "string"
      , [ Alcotest.test_case "timeout" `Quick test_classify_timeout_string
        ; Alcotest.test_case "not_connected" `Quick test_classify_not_connected
        ; Alcotest.test_case "write_pipe" `Quick test_classify_write_pipe_closed
        ; Alcotest.test_case "auth" `Quick test_classify_auth_string
        ; Alcotest.test_case "unknown_fatal" `Quick test_classify_unknown_fatal
        ] )
    ; ( "tagging"
      , [ Alcotest.test_case "roundtrip_retriable" `Quick test_tag_roundtrip
        ; Alcotest.test_case "roundtrip_fatal" `Quick test_tag_roundtrip_fatal
        ; Alcotest.test_case "roundtrip_auth" `Quick test_tag_roundtrip_auth
        ; Alcotest.test_case "format_fatal" `Quick test_tag_format
        ; Alcotest.test_case "format_retriable" `Quick test_tag_format_retriable
        ; Alcotest.test_case "is_retriable" `Quick test_is_retriable
        ; Alcotest.test_case "parse_untagged" `Quick test_parse_untagged
        ] )
    ; ( "insufficient_funds"
      , [ Alcotest.test_case "alpaca_buying_power" `Quick test_insufficient_funds_alpaca
        ; Alcotest.test_case "not_auth_failed" `Quick test_insufficient_funds_not_auth_failed
        ; Alcotest.test_case "not_retriable" `Quick test_insufficient_funds_not_retriable
        ; Alcotest.test_case "bare_phrase" `Quick test_insufficient_funds_bare_phrase
        ; Alcotest.test_case "full_incident_line" `Quick test_insufficient_funds_full_incident_line
        ; Alcotest.test_case "margin_call_not_exempted" `Quick
            test_insufficient_funds_margin_call_not_exempted
        ; Alcotest.test_case "market_data_not_exempted" `Quick
            test_insufficient_funds_market_data_not_exempted
        ; Alcotest.test_case "permissions_not_exempted" `Quick
            test_insufficient_funds_permissions_not_exempted
        ] )
    ]
