(** Tests for Deribit price converter — crypto ↔ USD cents. *)

open Sibyl_exchange.Deribit_price

let epsilon = 1e-9

let test_to_usd_cents_btc () =
  let t = create ~btc_usd_cents:9_500_000 ~eth_usd_cents:350_000 in
  (* 0.05 BTC at $95,000 = $4,750 = 475000 cents *)
  let result = to_usd_cents t ~underlying:"BTC" ~crypto_price:0.05 in
  Alcotest.(check int) "0.05 BTC → cents" 475_000 result

let test_to_usd_cents_eth () =
  let t = create ~btc_usd_cents:9_500_000 ~eth_usd_cents:350_000 in
  (* 1.0 ETH at $3,500 = $3,500 = 350000 cents *)
  let result = to_usd_cents t ~underlying:"ETH" ~crypto_price:1.0 in
  Alcotest.(check int) "1.0 ETH → cents" 350_000 result

let test_from_usd_cents_btc () =
  let t = create ~btc_usd_cents:9_500_000 ~eth_usd_cents:350_000 in
  (* 475000 cents at $95,000/BTC = 0.05 BTC *)
  let result = from_usd_cents t ~underlying:"BTC" ~usd_cents:475_000 in
  Alcotest.(check (float epsilon)) "cents → BTC" 0.05 result

let test_from_usd_cents_eth () =
  let t = create ~btc_usd_cents:9_500_000 ~eth_usd_cents:350_000 in
  let result = from_usd_cents t ~underlying:"ETH" ~usd_cents:350_000 in
  Alcotest.(check (float epsilon)) "cents → ETH" 1.0 result

let test_update_spot () =
  let t = create ~btc_usd_cents:9_500_000 ~eth_usd_cents:350_000 in
  update_spot t ~underlying:"BTC" ~usd_cents:10_000_000;
  (* 0.05 BTC at $100,000 = $5,000 = 500000 cents *)
  let result = to_usd_cents t ~underlying:"BTC" ~crypto_price:0.05 in
  Alcotest.(check int) "updated spot" 500_000 result

let test_unknown_underlying () =
  let t = create ~btc_usd_cents:9_500_000 ~eth_usd_cents:350_000 in
  let result = to_usd_cents t ~underlying:"SOL" ~crypto_price:1.0 in
  Alcotest.(check int) "unknown → 0" 0 result

let test_zero_crypto_price () =
  let t = create ~btc_usd_cents:9_500_000 ~eth_usd_cents:350_000 in
  let result = to_usd_cents t ~underlying:"BTC" ~crypto_price:0.0 in
  Alcotest.(check int) "zero price" 0 result

let test_case_insensitive () =
  let t = create ~btc_usd_cents:9_500_000 ~eth_usd_cents:350_000 in
  let r1 = to_usd_cents t ~underlying:"btc" ~crypto_price:0.01 in
  let r2 = to_usd_cents t ~underlying:"Btc" ~crypto_price:0.01 in
  let r3 = to_usd_cents t ~underlying:"BTC" ~crypto_price:0.01 in
  Alcotest.(check int) "lowercase" r1 r2;
  Alcotest.(check int) "mixed case" r2 r3

let test_roundtrip () =
  let t = create ~btc_usd_cents:9_500_000 ~eth_usd_cents:350_000 in
  let original_cents = 123_456 in
  let crypto = from_usd_cents t ~underlying:"BTC" ~usd_cents:original_cents in
  let back = to_usd_cents t ~underlying:"BTC" ~crypto_price:crypto in
  Alcotest.(check int) "roundtrip" original_cents back

let () =
  Alcotest.run
    "price_convert"
    [ ( "to_usd_cents"
      , [ Alcotest.test_case "btc" `Quick test_to_usd_cents_btc
        ; Alcotest.test_case "eth" `Quick test_to_usd_cents_eth
        ; Alcotest.test_case "zero" `Quick test_zero_crypto_price
        ; Alcotest.test_case "unknown" `Quick test_unknown_underlying
        ; Alcotest.test_case "case_insensitive" `Quick test_case_insensitive
        ] )
    ; ( "from_usd_cents"
      , [ Alcotest.test_case "btc" `Quick test_from_usd_cents_btc
        ; Alcotest.test_case "eth" `Quick test_from_usd_cents_eth
        ] )
    ; ( "lifecycle"
      , [ Alcotest.test_case "update_spot" `Quick test_update_spot
        ; Alcotest.test_case "roundtrip" `Quick test_roundtrip
        ] )
    ]
