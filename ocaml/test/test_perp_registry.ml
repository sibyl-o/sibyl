(** Tests for {!Sibyl_pricing.Perp_registry} — perp spec lookup + invariants. *)

open! Core
module PR = Sibyl_pricing.Perp_registry

let test_known_btc () =
  match PR.lookup ~underlying:"BTC" with
  | None -> Alcotest.fail "BTC should be a known perp"
  | Some s ->
    let { PR.settlement; contract_usd; margin; funding = _ } = s in
    Alcotest.(check bool) "BTC inverse" true (PR.equal_settlement settlement PR.Inverse);
    Alcotest.(check (option int)) "BTC contract_usd cents" (Some 1000) contract_usd;
    Alcotest.(check (float 1e-9)) "max leverage = 1/im_base" 50.0 (PR.max_leverage margin)

let test_case_insensitive () =
  Alcotest.(check bool) "lowercase btc resolves" true (Option.is_some (PR.lookup ~underlying:"btc"));
  Alcotest.(check bool) "lowercase eth resolves" true (Option.is_some (PR.lookup ~underlying:"eth"))

let test_unknown () =
  Alcotest.(check bool) "AAPL is not a perp" true (Option.is_none (PR.lookup ~underlying:"AAPL"));
  Alcotest.(check bool) "empty is not a perp" true (Option.is_none (PR.lookup ~underlying:""))

let test_funding_matches_deribit () =
  let s = Option.value_exn (PR.lookup ~underlying:"ETH") in
  Alcotest.(check (float 1e-12)) "Deribit dampener 0.05%" 0.0005 s.PR.funding.damp

let test_yojson_roundtrip () =
  let s = Option.value_exn (PR.lookup ~underlying:"ETH") in
  let s2 = PR.perp_spec_of_yojson (PR.yojson_of_perp_spec s) in
  Alcotest.(check bool) "yojson roundtrip" true (PR.equal_perp_spec s s2)

let () =
  Alcotest.run "Perp_registry"
    [ ( "lookup"
      , [ Alcotest.test_case "known_btc" `Quick test_known_btc
        ; Alcotest.test_case "case_insensitive" `Quick test_case_insensitive
        ; Alcotest.test_case "unknown" `Quick test_unknown
        ; Alcotest.test_case "funding_matches_deribit" `Quick test_funding_matches_deribit
        ; Alcotest.test_case "yojson_roundtrip" `Quick test_yojson_roundtrip
        ] )
    ]
