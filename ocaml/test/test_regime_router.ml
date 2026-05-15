(** Tests for regime router — IPC primary + native vol fallback. *)

open! Core

module R = Sibyl_trading.Regime
module RR = Sibyl_trading.Regime_router
module V = Sibyl_trading.Vol_regime

(* ── Helpers ─────────────────────────────────── *)

let tmp_base () =
  let dir = sprintf "/tmp/sibyl_dx_test_router_%d" (Random.int 100000) in
  Core_unix.mkdir_p dir;
  dir

let make_bridge () =
  let base_dir = tmp_base () in
  Sibyl_ipc.Bridge.create ~base_dir ()

let now_iso () =
  let now = Time_float.now () in
  Time_float.to_string_iso8601_basic now ~zone:Time_float.Zone.utc

let direction_testable =
  Alcotest.testable
    (fun fmt d -> Fmt.string fmt (Sexp.to_string (R.sexp_of_direction d)))
    (fun a b -> R.compare_direction a b = 0)

let vol_level_testable =
  Alcotest.testable
    (fun fmt vl -> Fmt.string fmt (Sexp.to_string (R.sexp_of_vol_level vl)))
    (fun a b -> R.compare_vol_level a b = 0)

(** Write a regime IPC JSON file directly. *)
let write_regime_json bridge ~direction ~probs ~vol ~updated_at ~source =
  let regime : Sibyl_ipc.Message.regime_ipc =
    { direction
    ; direction_probs = probs
    ; realized_vol_24h = vol
    ; updated_at
    ; source
    ; correlation_id = None
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_regime_ipc regime in
  let path = bridge.Sibyl_ipc.Bridge.base_dir ^/ "regime.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json ^ "\n")

(** Create a Vol_regime with some price data fed in. *)
let make_vol_regime ?(short_window = 5) ?(long_window = 20) ~prices () =
  let vr = V.create ~short_window ~long_window () in
  List.iter prices ~f:(fun p -> V.update vr ~mid_price:p);
  vr

(* ── Test 1: Fresh IPC — direction comes from IPC ─── *)

let test_fresh_ipc_direction () =
  let bridge = make_bridge () in
  write_regime_json bridge
    ~direction:0
    ~probs:[ 0.70; 0.20; 0.10 ]
    ~vol:0.42
    ~updated_at:(now_iso ())
    ~source:"hmm_v1";
  let prices = List.init 30 ~f:(fun i -> 100.0 +. Float.of_int i *. 0.1) in
  let vol_regime = make_vol_regime ~prices () in
  let state = RR.resolve ~bridge ~vol_regime ~max_stale_s:60.0 in
  Alcotest.(check direction_testable) "direction=Bull" R.Bull state.direction;
  Alcotest.(check string) "source=ipc" "ipc" state.source

(* ── Test 2: Fresh IPC — probs extracted correctly ── *)

let test_fresh_ipc_probs () =
  let bridge = make_bridge () in
  write_regime_json bridge
    ~direction:2
    ~probs:[ 0.10; 0.20; 0.70 ]
    ~vol:0.50
    ~updated_at:(now_iso ())
    ~source:"hmm_v1";
  let prices = List.init 30 ~f:(fun i -> 100.0 +. Float.of_int i *. 0.1) in
  let vol_regime = make_vol_regime ~prices () in
  let state = RR.resolve ~bridge ~vol_regime ~max_stale_s:60.0 in
  Alcotest.(check direction_testable) "direction=Bear" R.Bear state.direction;
  let (p_bull, p_neutral, p_bear) = state.direction_probs in
  Alcotest.(check (float 0.001)) "p_bull" 0.10 p_bull;
  Alcotest.(check (float 0.001)) "p_neutral" 0.20 p_neutral;
  Alcotest.(check (float 0.001)) "p_bear" 0.70 p_bear

(* ── Test 3: Stale IPC — falls back to default ───── *)

let test_stale_ipc_fallback () =
  let bridge = make_bridge () in
  write_regime_json bridge
    ~direction:0
    ~probs:[ 0.70; 0.20; 0.10 ]
    ~vol:0.42
    ~updated_at:"2020-01-01T00:00:00Z"
    ~source:"hmm_v1";
  let prices = List.init 30 ~f:(fun i -> 100.0 +. Float.of_int i *. 0.1) in
  let vol_regime = make_vol_regime ~prices () in
  let state = RR.resolve ~bridge ~vol_regime ~max_stale_s:60.0 in
  Alcotest.(check direction_testable) "direction=Neutral" R.Neutral state.direction;
  Alcotest.(check string) "source=default" "default" state.source

(* ── Test 4: No IPC file — falls back to default ──── *)

let test_no_ipc_file () =
  let bridge = make_bridge () in
  let prices = List.init 30 ~f:(fun i -> 100.0 +. Float.of_int i *. 0.1) in
  let vol_regime = make_vol_regime ~prices () in
  let state = RR.resolve ~bridge ~vol_regime ~max_stale_s:60.0 in
  Alcotest.(check direction_testable) "direction=Neutral" R.Neutral state.direction;
  Alcotest.(check string) "source=default" "default" state.source

(* ── Test 5: Vol always from native — regardless of IPC ── *)

let test_vol_always_native () =
  let bridge = make_bridge () in
  (* Write fresh IPC with some vol value — should be ignored *)
  write_regime_json bridge
    ~direction:0
    ~probs:[ 0.70; 0.20; 0.10 ]
    ~vol:0.99
    ~updated_at:(now_iso ())
    ~source:"hmm_v1";
  (* Feed stable prices — vol_regime should classify as Normal_vol
     (insufficient data with small window still Normal) *)
  let prices = List.init 30 ~f:(fun i -> 100.0 +. Float.of_int i *. 0.1) in
  let vol_regime = make_vol_regime ~prices () in
  let native_vol = V.realized_vol vol_regime in
  let state = RR.resolve ~bridge ~vol_regime ~max_stale_s:60.0 in
  (* realized_vol in state should match native, not IPC's 0.99 *)
  Alcotest.(check (float 1e-6)) "realized_vol from native" native_vol state.realized_vol;
  (* Vol level comes from native classify *)
  let expected_vl = V.classify vol_regime in
  Alcotest.(check vol_level_testable) "vol_level from native" expected_vl state.vol_level

(* ── Test 6: Vol native even when IPC missing ────── *)

let test_vol_native_no_ipc () =
  let bridge = make_bridge () in
  let prices = List.init 30 ~f:(fun i -> 100.0 +. Float.of_int i *. 0.1) in
  let vol_regime = make_vol_regime ~prices () in
  let native_vol = V.realized_vol vol_regime in
  let state = RR.resolve ~bridge ~vol_regime ~max_stale_s:60.0 in
  Alcotest.(check (float 1e-6)) "realized_vol from native" native_vol state.realized_vol;
  let expected_vl = V.classify vol_regime in
  Alcotest.(check vol_level_testable) "vol_level from native" expected_vl state.vol_level

(* ── Test 7: Bad probs list — wrong length → default probs ── *)

let test_bad_probs_list () =
  let bridge = make_bridge () in
  (* Write regime with only 2 probs instead of 3 *)
  write_regime_json bridge
    ~direction:1
    ~probs:[ 0.50; 0.50 ]
    ~vol:0.30
    ~updated_at:(now_iso ())
    ~source:"hmm_v1";
  let prices = List.init 30 ~f:(fun i -> 100.0 +. Float.of_int i *. 0.1) in
  let vol_regime = make_vol_regime ~prices () in
  let state = RR.resolve ~bridge ~vol_regime ~max_stale_s:60.0 in
  (* Direction should still be parsed from IPC *)
  Alcotest.(check direction_testable) "direction=Neutral" R.Neutral state.direction;
  Alcotest.(check string) "source=ipc" "ipc" state.source;
  (* Probs should fall back to default uniform *)
  let (p_bull, p_neutral, p_bear) = state.direction_probs in
  Alcotest.(check (float 0.001)) "p_bull default" 0.333 p_bull;
  Alcotest.(check (float 0.001)) "p_neutral default" 0.334 p_neutral;
  Alcotest.(check (float 0.001)) "p_bear default" 0.333 p_bear

(* ── Test 8: Empty probs list → default probs ──────── *)

let test_empty_probs_list () =
  let bridge = make_bridge () in
  write_regime_json bridge
    ~direction:0
    ~probs:[]
    ~vol:0.30
    ~updated_at:(now_iso ())
    ~source:"hmm_v1";
  let prices = List.init 30 ~f:(fun i -> 100.0 +. Float.of_int i *. 0.1) in
  let vol_regime = make_vol_regime ~prices () in
  let state = RR.resolve ~bridge ~vol_regime ~max_stale_s:60.0 in
  let (p_bull, p_neutral, p_bear) = state.direction_probs in
  Alcotest.(check (float 0.001)) "p_bull default" 0.333 p_bull;
  Alcotest.(check (float 0.001)) "p_neutral default" 0.334 p_neutral;
  Alcotest.(check (float 0.001)) "p_bear default" 0.333 p_bear

(* ── Test 9: updated_at is recent (non-zero) ──────── *)

let test_updated_at_recent () =
  let bridge = make_bridge () in
  let prices = List.init 30 ~f:(fun i -> 100.0 +. Float.of_int i *. 0.1) in
  let vol_regime = make_vol_regime ~prices () in
  let state = RR.resolve ~bridge ~vol_regime ~max_stale_s:60.0 in
  Alcotest.(check bool) "updated_at > 0" true Float.(state.updated_at > 0.0)

(* ── Test 10: probs_of_list with 4 elements → default ─ *)

let test_four_probs_defaults () =
  let bridge = make_bridge () in
  write_regime_json bridge
    ~direction:2
    ~probs:[ 0.25; 0.25; 0.25; 0.25 ]
    ~vol:0.30
    ~updated_at:(now_iso ())
    ~source:"hmm_v1";
  let prices = List.init 30 ~f:(fun i -> 100.0 +. Float.of_int i *. 0.1) in
  let vol_regime = make_vol_regime ~prices () in
  let state = RR.resolve ~bridge ~vol_regime ~max_stale_s:60.0 in
  let (p_bull, _p_neutral, p_bear) = state.direction_probs in
  (* Should be default uniform, not [0.25; 0.25; 0.25; 0.25] *)
  Alcotest.(check (float 0.001)) "p_bull default" 0.333 p_bull;
  Alcotest.(check (float 0.001)) "p_bear default" 0.333 p_bear

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "regime_router"
    [ ( "ipc_fresh"
      , [ Alcotest.test_case "direction_from_ipc" `Quick test_fresh_ipc_direction
        ; Alcotest.test_case "probs_from_ipc" `Quick test_fresh_ipc_probs
        ] )
    ; ( "fallback"
      , [ Alcotest.test_case "stale_ipc" `Quick test_stale_ipc_fallback
        ; Alcotest.test_case "no_ipc_file" `Quick test_no_ipc_file
        ] )
    ; ( "vol_native"
      , [ Alcotest.test_case "vol_with_ipc" `Quick test_vol_always_native
        ; Alcotest.test_case "vol_without_ipc" `Quick test_vol_native_no_ipc
        ] )
    ; ( "probs_fallback"
      , [ Alcotest.test_case "bad_length_2" `Quick test_bad_probs_list
        ; Alcotest.test_case "empty_list" `Quick test_empty_probs_list
        ; Alcotest.test_case "four_elements" `Quick test_four_probs_defaults
        ] )
    ; ( "misc"
      , [ Alcotest.test_case "updated_at_recent" `Quick test_updated_at_recent
        ] )
    ]
