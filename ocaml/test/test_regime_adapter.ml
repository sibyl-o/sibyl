(** Tests for regime adapter 3×3 multiplier lookup tables. *)

open! Core

module R = Sibyl_trading.Regime
module RA = Sibyl_trading.Regime_adapter

(** Helper: build a regime_state with given direction and vol_level. *)
let make_state dir vol =
  { R.default_regime_state with direction = dir; vol_level = vol }

let fl = Alcotest.(float 0.001)

(* ── Test 1: neutral/normal = all 1.0x (identity) ────── *)

let test_neutral_normal () =
  let a = RA.adapt (make_state R.Neutral R.Normal_vol) in
  Alcotest.(check fl) "tolerance" 1.0 a.tolerance_mult;
  Alcotest.(check fl) "spread" 1.0 a.spread_mult;
  Alcotest.(check fl) "position_cap" 1.0 a.position_cap_mult;
  Alcotest.(check fl) "entry_z" 1.0 a.entry_z_mult

(* ── Test 2: bull/low_vol = most relaxed ────────────── *)

let test_bull_low () =
  let a = RA.adapt (make_state R.Bull R.Low_vol) in
  Alcotest.(check fl) "tolerance" 1.5 a.tolerance_mult;
  Alcotest.(check fl) "spread" 0.8 a.spread_mult;
  Alcotest.(check fl) "position_cap" 1.0 a.position_cap_mult;
  Alcotest.(check fl) "entry_z" 1.3 a.entry_z_mult

(* ── Test 3: bear/high_vol = tightest ───────────────── *)

let test_bear_high () =
  let a = RA.adapt (make_state R.Bear R.High_vol) in
  Alcotest.(check fl) "tolerance" 0.5 a.tolerance_mult;
  Alcotest.(check fl) "spread" 2.5 a.spread_mult;
  Alcotest.(check fl) "position_cap" 0.5 a.position_cap_mult;
  Alcotest.(check fl) "entry_z" 0.6 a.entry_z_mult

(* ── Test 4: bear/normal_vol ────────────────────────── *)

let test_bear_normal () =
  let a = RA.adapt (make_state R.Bear R.Normal_vol) in
  Alcotest.(check fl) "tolerance" 0.6 a.tolerance_mult;
  Alcotest.(check fl) "spread" 1.5 a.spread_mult;
  Alcotest.(check fl) "position_cap" 0.6 a.position_cap_mult;
  Alcotest.(check fl) "entry_z" 0.7 a.entry_z_mult

(* ── Test 5: bull/high_vol ──────────────────────────── *)

let test_bull_high () =
  let a = RA.adapt (make_state R.Bull R.High_vol) in
  Alcotest.(check fl) "tolerance" 0.8 a.tolerance_mult;
  Alcotest.(check fl) "spread" 1.5 a.spread_mult;
  Alcotest.(check fl) "position_cap" 0.8 a.position_cap_mult;
  Alcotest.(check fl) "entry_z" 0.8 a.entry_z_mult

(* ── Test 6: neutral/low_vol ────────────────────────── *)

let test_neutral_low () =
  let a = RA.adapt (make_state R.Neutral R.Low_vol) in
  Alcotest.(check fl) "tolerance" 1.2 a.tolerance_mult;
  Alcotest.(check fl) "spread" 0.9 a.spread_mult;
  Alcotest.(check fl) "position_cap" 1.0 a.position_cap_mult;
  Alcotest.(check fl) "entry_z" 1.0 a.entry_z_mult

(* ── Test 7: neutral/high_vol ───────────────────────── *)

let test_neutral_high () =
  let a = RA.adapt (make_state R.Neutral R.High_vol) in
  Alcotest.(check fl) "tolerance" 0.7 a.tolerance_mult;
  Alcotest.(check fl) "spread" 1.8 a.spread_mult;
  Alcotest.(check fl) "position_cap" 0.6 a.position_cap_mult;
  Alcotest.(check fl) "entry_z" 0.7 a.entry_z_mult

(* ── Test 8: default_adaptation is all 1.0x ─────────── *)

let test_default_adaptation () =
  let d = RA.default_adaptation in
  Alcotest.(check fl) "tolerance" 1.0 d.tolerance_mult;
  Alcotest.(check fl) "spread" 1.0 d.spread_mult;
  Alcotest.(check fl) "position_cap" 1.0 d.position_cap_mult;
  Alcotest.(check fl) "entry_z" 1.0 d.entry_z_mult

(* ── Test 9: all 9 cells produce valid (positive) mults ── *)

let test_all_cells_positive () =
  let dirs = [ R.Bull; R.Neutral; R.Bear ] in
  let vols = [ R.Low_vol; R.Normal_vol; R.High_vol ] in
  List.iter dirs ~f:(fun dir ->
    List.iter vols ~f:(fun vol ->
      let a = RA.adapt (make_state dir vol) in
      let label d v field =
        sprintf "%d/%d %s" (R.int_of_direction d) (R.int_of_vol_level v) field
      in
      Alcotest.(check bool) (label dir vol "tolerance>0")
        true Float.(a.tolerance_mult > 0.0);
      Alcotest.(check bool) (label dir vol "spread>0")
        true Float.(a.spread_mult > 0.0);
      Alcotest.(check bool) (label dir vol "position_cap>0")
        true Float.(a.position_cap_mult > 0.0);
      Alcotest.(check bool) (label dir vol "entry_z>0")
        true Float.(a.entry_z_mult > 0.0)))

(* ── Test 10: bull/normal ───────────────────────────── *)

let test_bull_normal () =
  let a = RA.adapt (make_state R.Bull R.Normal_vol) in
  Alcotest.(check fl) "tolerance" 1.2 a.tolerance_mult;
  Alcotest.(check fl) "spread" 1.0 a.spread_mult;
  Alcotest.(check fl) "position_cap" 1.0 a.position_cap_mult;
  Alcotest.(check fl) "entry_z" 1.0 a.entry_z_mult

(* ── Test 11: bear/low_vol ──────────────────────────── *)

let test_bear_low () =
  let a = RA.adapt (make_state R.Bear R.Low_vol) in
  Alcotest.(check fl) "tolerance" 0.8 a.tolerance_mult;
  Alcotest.(check fl) "spread" 1.2 a.spread_mult;
  Alcotest.(check fl) "position_cap" 0.8 a.position_cap_mult;
  Alcotest.(check fl) "entry_z" 0.8 a.entry_z_mult

(* ── Test 12: bear regime tighter than bull across all vols ── *)

let test_bear_tighter_than_bull () =
  let vols = [ R.Low_vol; R.Normal_vol; R.High_vol ] in
  List.iter vols ~f:(fun vol ->
    let bull = RA.adapt (make_state R.Bull vol) in
    let bear = RA.adapt (make_state R.Bear vol) in
    let label v field =
      sprintf "vol=%d bear_%s <= bull_%s" (R.int_of_vol_level v) field field
    in
    (* Bear always has lower tolerance (tighter risk) *)
    Alcotest.(check bool) (label vol "tolerance")
      true Float.(bear.tolerance_mult <= bull.tolerance_mult);
    (* Bear always has wider spread *)
    Alcotest.(check bool) (label vol "spread")
      true Float.(bear.spread_mult >= bull.spread_mult);
    (* Bear always has smaller or equal position cap *)
    Alcotest.(check bool) (label vol "position_cap")
      true Float.(bear.position_cap_mult <= bull.position_cap_mult);
    (* Bear always has smaller or equal entry_z *)
    Alcotest.(check bool) (label vol "entry_z")
      true Float.(bear.entry_z_mult <= bull.entry_z_mult))

(* ── Runner ──────────────────────────────────────────── *)

let () =
  Alcotest.run
    "regime_adapter"
    [ ( "specific_cells"
      , [ Alcotest.test_case "neutral/normal_identity" `Quick test_neutral_normal
        ; Alcotest.test_case "bull/low_relaxed" `Quick test_bull_low
        ; Alcotest.test_case "bear/high_tightest" `Quick test_bear_high
        ; Alcotest.test_case "bear/normal" `Quick test_bear_normal
        ; Alcotest.test_case "bull/high" `Quick test_bull_high
        ; Alcotest.test_case "neutral/low" `Quick test_neutral_low
        ; Alcotest.test_case "neutral/high" `Quick test_neutral_high
        ; Alcotest.test_case "bull/normal" `Quick test_bull_normal
        ; Alcotest.test_case "bear/low" `Quick test_bear_low
        ] )
    ; ( "defaults"
      , [ Alcotest.test_case "default_adaptation_all_1x" `Quick test_default_adaptation
        ] )
    ; ( "invariants"
      , [ Alcotest.test_case "all_9_cells_positive" `Quick test_all_cells_positive
        ; Alcotest.test_case "bear_tighter_than_bull" `Quick test_bear_tighter_than_bull
        ] )
    ]
