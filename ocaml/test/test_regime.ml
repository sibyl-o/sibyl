(** Tests for regime state types (direction × vol_level). *)

open! Core

module R = Sibyl_trading.Regime

(* ── Test 1: direction int roundtrip ──────────── *)

let test_direction_roundtrip () =
  let cases = [ (R.Bull, 0); (R.Neutral, 1); (R.Bear, 2) ] in
  List.iter cases ~f:(fun (dir, expected_int) ->
    let i = R.int_of_direction dir in
    Alcotest.(check int) (sprintf "int_of %d" expected_int) expected_int i;
    let dir2 = R.direction_of_int i in
    Alcotest.(check int) (sprintf "roundtrip %d" expected_int)
      0 (R.compare_direction dir dir2))

(* ── Test 2: invalid direction int defaults to Neutral ── *)

let test_direction_invalid_defaults_neutral () =
  let invalid_ints = [ -1; 3; 42; 999; -100 ] in
  List.iter invalid_ints ~f:(fun i ->
    let dir = R.direction_of_int i in
    Alcotest.(check int) (sprintf "invalid %d → Neutral" i)
      0 (R.compare_direction dir R.Neutral))

(* ── Test 3: vol_level int roundtrip ─────────── *)

let test_vol_level_roundtrip () =
  let cases = [ (R.Low_vol, 0); (R.Normal_vol, 1); (R.High_vol, 2) ] in
  List.iter cases ~f:(fun (vl, expected_int) ->
    let i = R.int_of_vol_level vl in
    Alcotest.(check int) (sprintf "int_of %d" expected_int) expected_int i;
    let vl2 = R.vol_level_of_int i in
    Alcotest.(check int) (sprintf "roundtrip %d" expected_int)
      0 (R.compare_vol_level vl vl2))

(* ── Test 4: invalid vol_level int defaults to Normal_vol ── *)

let test_vol_level_invalid_defaults_normal () =
  let invalid_ints = [ -1; 3; 42; 999; -100 ] in
  List.iter invalid_ints ~f:(fun i ->
    let vl = R.vol_level_of_int i in
    Alcotest.(check int) (sprintf "invalid %d → Normal_vol" i)
      0 (R.compare_vol_level vl R.Normal_vol))

(* ── Test 5: default_regime_state fields ──────── *)

let test_default_state () =
  let s = R.default_regime_state in
  Alcotest.(check int) "direction Neutral"
    0 (R.compare_direction s.direction R.Neutral);
  Alcotest.(check int) "vol_level Normal_vol"
    0 (R.compare_vol_level s.vol_level R.Normal_vol);
  Alcotest.(check string) "source default" "default" s.source;
  Alcotest.(check (float 0.001)) "realized_vol 0" 0.0 s.realized_vol;
  Alcotest.(check (float 0.001)) "updated_at 0" 0.0 s.updated_at

(* ── Test 6: direction_probs sum to ~1.0 ──────── *)

let test_direction_probs_sum () =
  let s = R.default_regime_state in
  let (p_bull, p_neutral, p_bear) = s.direction_probs in
  let sum = p_bull +. p_neutral +. p_bear in
  Alcotest.(check (float 0.001)) "probs sum to 1.0" 1.0 sum

(* ── Test 7: direction sexp roundtrip ─────────── *)

let test_direction_sexp_roundtrip () =
  let dirs = [ R.Bull; R.Neutral; R.Bear ] in
  List.iter dirs ~f:(fun dir ->
    let sexp = R.sexp_of_direction dir in
    let dir2 = R.direction_of_sexp sexp in
    Alcotest.(check int) "sexp roundtrip"
      0 (R.compare_direction dir dir2))

(* ── Test 8: vol_level sexp roundtrip ─────────── *)

let test_vol_level_sexp_roundtrip () =
  let vls = [ R.Low_vol; R.Normal_vol; R.High_vol ] in
  List.iter vls ~f:(fun vl ->
    let sexp = R.sexp_of_vol_level vl in
    let vl2 = R.vol_level_of_sexp sexp in
    Alcotest.(check int) "sexp roundtrip"
      0 (R.compare_vol_level vl vl2))

(* ── Test 9: int_of_direction distinct values ─── *)

let test_direction_ints_distinct () =
  let ints = List.map [ R.Bull; R.Neutral; R.Bear ] ~f:R.int_of_direction in
  let deduped = List.dedup_and_sort ints ~compare:Int.compare in
  Alcotest.(check int) "3 distinct ints" 3 (List.length deduped)

(* ── Test 10: int_of_vol_level distinct values ── *)

let test_vol_level_ints_distinct () =
  let ints = List.map [ R.Low_vol; R.Normal_vol; R.High_vol ] ~f:R.int_of_vol_level in
  let deduped = List.dedup_and_sort ints ~compare:Int.compare in
  Alcotest.(check int) "3 distinct ints" 3 (List.length deduped)

(* ── Test 11: direction_probs individual bounds ── *)

let test_direction_probs_bounds () =
  let s = R.default_regime_state in
  let (p_bull, p_neutral, p_bear) = s.direction_probs in
  let check_range label v =
    Alcotest.(check bool) (sprintf "%s >= 0" label) true (Float.(v >= 0.0));
    Alcotest.(check bool) (sprintf "%s <= 1" label) true (Float.(v <= 1.0))
  in
  check_range "p_bull" p_bull;
  check_range "p_neutral" p_neutral;
  check_range "p_bear" p_bear

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "regime"
    [ ( "direction"
      , [ Alcotest.test_case "int_roundtrip" `Quick test_direction_roundtrip
        ; Alcotest.test_case "invalid_defaults_neutral" `Quick test_direction_invalid_defaults_neutral
        ; Alcotest.test_case "sexp_roundtrip" `Quick test_direction_sexp_roundtrip
        ; Alcotest.test_case "ints_distinct" `Quick test_direction_ints_distinct
        ] )
    ; ( "vol_level"
      , [ Alcotest.test_case "int_roundtrip" `Quick test_vol_level_roundtrip
        ; Alcotest.test_case "invalid_defaults_normal" `Quick test_vol_level_invalid_defaults_normal
        ; Alcotest.test_case "sexp_roundtrip" `Quick test_vol_level_sexp_roundtrip
        ; Alcotest.test_case "ints_distinct" `Quick test_vol_level_ints_distinct
        ] )
    ; ( "default_state"
      , [ Alcotest.test_case "fields" `Quick test_default_state
        ; Alcotest.test_case "probs_sum" `Quick test_direction_probs_sum
        ; Alcotest.test_case "probs_bounds" `Quick test_direction_probs_bounds
        ] )
    ]
