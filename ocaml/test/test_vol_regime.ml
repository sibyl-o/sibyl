(** Tests for Vol_regime — rolling realized vol → percentile → vol_level. *)

open! Core

module V = Sibyl_trading.Vol_regime
module R = Sibyl_trading.Regime

(* ── helpers ─────────────────────────────────────────────── *)

let vol_level_testable =
  Alcotest.testable
    (fun fmt vl -> Fmt.string fmt (Sexp.to_string (R.sexp_of_vol_level vl)))
    (fun a b -> R.compare_vol_level a b = 0)

let feed_constant t ~price ~n =
  for _ = 1 to n do
    V.update t ~mid_price:price
  done

let feed_volatile t ~base ~amplitude ~n =
  for i = 1 to n do
    let sign = if i mod 2 = 0 then 1.0 else -1.0 in
    let p = base +. (sign *. amplitude) in
    V.update t ~mid_price:p
  done

(* ── Test 1: create has zero observation count ───────────── *)

let test_create_zero_obs () =
  let t = V.create () in
  Alcotest.(check int) "obs=0" 0 (V.observation_count t)

(* ── Test 2: update increments observations ──────────────── *)

let test_update_increments () =
  let t = V.create () in
  V.update t ~mid_price:100.0;
  V.update t ~mid_price:101.0;
  V.update t ~mid_price:102.0;
  Alcotest.(check int) "obs=3" 3 (V.observation_count t)

(* ── Test 3: insufficient data → Normal_vol ──────────────── *)

let test_insufficient_data_normal () =
  let t = V.create ~short_window:30 () in
  (* feed only 10 prices — well below short_window *)
  for i = 1 to 10 do
    V.update t ~mid_price:(100.0 +. Float.of_int i *. 0.1)
  done;
  Alcotest.(check vol_level_testable)
    "classify" R.Normal_vol (V.classify t)

(* ── Test 4: realized_vol is 0.0 with only 1 observation ── *)

let test_realized_vol_one_obs () =
  let t = V.create () in
  V.update t ~mid_price:100.0;
  Alcotest.(check (float 1e-12)) "rv=0" 0.0 (V.realized_vol t)

(* ── Test 5: realized_vol > 0 with price changes ────────── *)

let test_realized_vol_positive () =
  let t = V.create ~short_window:5 () in
  List.iter [ 100.0; 102.0; 98.0; 105.0; 97.0 ] ~f:(fun p ->
    V.update t ~mid_price:p);
  let rv = V.realized_vol t in
  Alcotest.(check bool) "rv > 0" true Float.(rv > 0.0)

(* ── Test 6: stable prices → Low_vol ────────────────────── *)

let test_stable_low_vol () =
  let short = 10 in
  let long = 50 in
  let t = V.create ~short_window:short ~long_window:long () in
  (* Fill history with volatile data first to establish a high baseline *)
  feed_volatile t ~base:100.0 ~amplitude:10.0 ~n:(short + long);
  (* Feed near-stable prices (tiny variance, not constant) to push vol
     well below the volatile baseline.  Constant prices would yield
     identical 0.0 vol snapshots, which the percentile guard maps to 0.5
     (Normal_vol), so we use small jitter that produces distinguishable
     but very low vol snapshots. *)
  for i = 1 to short + long do
    V.update t ~mid_price:(100.0 +. Float.of_int (i mod 5) *. 0.01)
  done;
  Alcotest.(check vol_level_testable)
    "stable → Low_vol" R.Low_vol (V.classify t)

(* ── Test 7: volatile prices → High_vol ─────────────────── *)

let test_volatile_high_vol () =
  let short = 10 in
  let long = 50 in
  let t = V.create ~short_window:short ~long_window:long () in
  (* Fill most of history with tiny-variance prices (near-zero vol) *)
  for i = 1 to short + long + 20 do
    V.update t ~mid_price:(100.0 +. Float.of_int (i mod 3) *. 0.001)
  done;
  (* Now feed a short burst of highly volatile prices.
     This overwrites only the last ~short entries in the price ring,
     giving a high realized_vol that exceeds most of the history. *)
  feed_volatile t ~base:100.0 ~amplitude:20.0 ~n:short;
  Alcotest.(check vol_level_testable)
    "volatile → High_vol" R.High_vol (V.classify t)

(* ── Test 8: percentile in [0, 1] range ─────────────────── *)

let test_percentile_bounds () =
  let t = V.create ~short_window:5 ~long_window:20 () in
  for i = 1 to 40 do
    let p = 100.0 +. Float.of_int (i mod 7) *. 0.5 in
    V.update t ~mid_price:p
  done;
  let pct = V.current_percentile t in
  Alcotest.(check bool) "pct >= 0" true Float.(pct >= 0.0);
  Alcotest.(check bool) "pct <= 1" true Float.(pct <= 1.0)

(* ── Test 9: non-positive price ignored ─────────────────── *)

let test_nonpositive_ignored () =
  let t = V.create () in
  V.update t ~mid_price:100.0;
  V.update t ~mid_price:0.0;
  V.update t ~mid_price:(-5.0);
  Alcotest.(check int) "obs=1" 1 (V.observation_count t)

(* ── Test 10: realized_vol is 0 for constant prices ─────── *)

let test_realized_vol_constant () =
  let t = V.create ~short_window:5 () in
  feed_constant t ~price:50.0 ~n:10;
  Alcotest.(check (float 1e-12)) "rv=0 for constant" 0.0 (V.realized_vol t)

(* ── Test 11: all identical vols → Normal_vol (not Low) ──── *)

let test_identical_vols_normal () =
  let short = 10 in
  let long = 50 in
  let t = V.create ~short_window:short ~long_window:long () in
  (* Constant prices → all realized vol snapshots are 0.0.
     When all vols are identical, percentile is undefined;
     the guard returns 0.5 → Normal_vol. *)
  feed_constant t ~price:100.0 ~n:(short + long);
  Alcotest.(check vol_level_testable)
    "constant → Normal_vol" R.Normal_vol (V.classify t)

(* ── Test: single return must produce non-zero vol ──────── *)

let test_single_return_nonzero_vol () =
  (* With exactly 2 prices (1 return), vol must be non-zero when prices differ *)
  let t = V.create ~short_window:30 ~long_window:50 () in
  V.update t ~mid_price:100.0;
  V.update t ~mid_price:105.0;
  (* realized_vol should use |return| * sqrt(bars_per_year), not 0 *)
  let rv = V.realized_vol t in
  Alcotest.(check bool) "single return vol > 0" true Float.(rv > 0.0)

(* ── Runner ──────────────────────────────────────────────── *)

let () =
  Alcotest.run
    "vol_regime"
    [ ( "create"
      , [ Alcotest.test_case "zero_obs" `Quick test_create_zero_obs ] )
    ; ( "update"
      , [ Alcotest.test_case "increments" `Quick test_update_increments
        ; Alcotest.test_case "nonpositive_ignored" `Quick test_nonpositive_ignored
        ] )
    ; ( "realized_vol"
      , [ Alcotest.test_case "one_obs_zero" `Quick test_realized_vol_one_obs
        ; Alcotest.test_case "positive_with_changes" `Quick test_realized_vol_positive
        ; Alcotest.test_case "constant_zero" `Quick test_realized_vol_constant
        ] )
    ; ( "classify"
      , [ Alcotest.test_case "insufficient_normal" `Quick test_insufficient_data_normal
        ; Alcotest.test_case "stable_low" `Quick test_stable_low_vol
        ; Alcotest.test_case "volatile_high" `Quick test_volatile_high_vol
        ; Alcotest.test_case "identical_vols_normal" `Quick test_identical_vols_normal
        ; Alcotest.test_case "single_return_nonzero" `Quick test_single_return_nonzero_vol
        ] )
    ; ( "percentile"
      , [ Alcotest.test_case "bounds" `Quick test_percentile_bounds ] )
    ]
