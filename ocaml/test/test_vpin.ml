(** Tests for VPIN estimator. *)

open! Core
open Sibyl_contract.Instrument

let small_config : Sibyl_risk.Vpin.config =
  { bucket_volume = 10; n_buckets = 5
  ; toxicity_threshold = 0.7; scale_threshold = 0.5
  ; min_scale = 0.3 }

(* ── Test 1: Empty returns NaN ── *)

let test_empty_nan () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  Alcotest.(check bool) "nan" true (Float.is_nan (Sibyl_risk.Vpin.vpin t))

(* ── Test 2: Single bucket ── *)

let test_single_bucket () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  (* 10 buys, fills one bucket → imbalance = |10 - 0| / 10 = 1.0 *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:10 ~side:(Some Buy);
  let v = Sibyl_risk.Vpin.vpin t in
  Alcotest.(check (float 0.01)) "all buys" 1.0 v

(* ── Test 3: Balanced bucket ── *)

let test_balanced_bucket () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:(Some Buy);
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:(Some Sell);
  let v = Sibyl_risk.Vpin.vpin t in
  Alcotest.(check (float 0.01)) "balanced" 0.0 v

(* ── Test 4: Toxicity blocks ── *)

let test_toxicity_blocks () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  (* Fill 1 bucket with all buys → VPIN = 1.0 > 0.7 *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:10 ~side:(Some Buy);
  let result = Sibyl_risk.Vpin.check t in
  Alcotest.(check bool) "blocked" false result.approved

(* ── Test 5: Scale threshold scales ── *)

let test_scale_threshold () =
  let config = { small_config with toxicity_threshold = 1.0; scale_threshold = 0.4 } in
  let t = Sibyl_risk.Vpin.create ~config () in
  (* 7 buys + 3 sells → imbalance = |7-3|/10 = 0.4, fill 2 buckets *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:7 ~side:(Some Buy);
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:3 ~side:(Some Sell);
  (* 8 buys + 2 sells → imbalance = 0.6 *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:8 ~side:(Some Buy);
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:2 ~side:(Some Sell);
  let result = Sibyl_risk.Vpin.check t in
  Alcotest.(check bool) "approved but scaled" true result.approved;
  Alcotest.(check bool) "scale < 1" true Float.(result.scale < 1.0)

(* ── Test 6: Below threshold → full scale ── *)

let test_below_threshold () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:6 ~side:(Some Buy);
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:4 ~side:(Some Sell);
  let result = Sibyl_risk.Vpin.check t in
  Alcotest.(check bool) "approved" true result.approved;
  Alcotest.(check (float 0.01)) "full scale" 1.0 result.scale

(* ── Test 7: BVC classification ── *)

let test_bvc_mode () =
  let t = Sibyl_risk.Vpin.create ~config:small_config ~classification:(`Bvc 20) () in
  (* First trade can't classify *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:None;
  (* Price up → mostly buys *)
  Sibyl_risk.Vpin.update t ~price_cents:101_00 ~volume:5 ~side:None;
  (* Bucket filled, should have some value *)
  let v = Sibyl_risk.Vpin.vpin t in
  Alcotest.(check bool) "has value" true (not (Float.is_nan v))

(* ── Test 8: Reset clears state ── *)

let test_reset () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:10 ~side:(Some Buy);
  Sibyl_risk.Vpin.reset t;
  Alcotest.(check bool) "nan after reset" true (Float.is_nan (Sibyl_risk.Vpin.vpin t))

(* ── Test 9: Ring buffer wraps ── *)

let test_ring_wraps () =
  let config = { small_config with n_buckets = 3 } in
  let t = Sibyl_risk.Vpin.create ~config () in
  (* Fill 5 buckets (wraps around the 3-bucket ring) *)
  for _ = 1 to 5 do
    Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:10 ~side:(Some Buy)
  done;
  let v = Sibyl_risk.Vpin.vpin t in
  Alcotest.(check (float 0.01)) "wrapped" 1.0 v

(* ── Test 10: Partial bucket not counted ── *)

let test_partial_bucket () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  (* Only 5 of 10 needed *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:(Some Buy);
  Alcotest.(check bool) "still nan" true (Float.is_nan (Sibyl_risk.Vpin.vpin t))

(* ── Test 11: Zero volume ignored ── *)

let test_zero_volume () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:0 ~side:(Some Buy);
  Alcotest.(check bool) "still nan" true (Float.is_nan (Sibyl_risk.Vpin.vpin t))

(* ── Test 12: Multi-bucket rolling mean ── *)

let test_rolling_mean () =
  let config = { small_config with n_buckets = 2 } in
  let t = Sibyl_risk.Vpin.create ~config () in
  (* Bucket 1: all buys → imbalance 1.0 *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:10 ~side:(Some Buy);
  (* Bucket 2: balanced → imbalance 0.0 *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:(Some Buy);
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:(Some Sell);
  let v = Sibyl_risk.Vpin.vpin t in
  Alcotest.(check (float 0.01)) "mean" 0.5 v

(* ── Runner ── *)

let () =
  Alcotest.run
    "vpin"
    [ ( "basic"
      , [ Alcotest.test_case "empty_nan" `Quick test_empty_nan
        ; Alcotest.test_case "single_bucket" `Quick test_single_bucket
        ; Alcotest.test_case "balanced" `Quick test_balanced_bucket
        ; Alcotest.test_case "rolling_mean" `Quick test_rolling_mean
        ] )
    ; ( "gate"
      , [ Alcotest.test_case "toxicity_blocks" `Quick test_toxicity_blocks
        ; Alcotest.test_case "scale_threshold" `Quick test_scale_threshold
        ; Alcotest.test_case "below_threshold" `Quick test_below_threshold
        ] )
    ; ( "classification"
      , [ Alcotest.test_case "bvc_mode" `Quick test_bvc_mode
        ] )
    ; ( "edge"
      , [ Alcotest.test_case "reset" `Quick test_reset
        ; Alcotest.test_case "ring_wraps" `Quick test_ring_wraps
        ; Alcotest.test_case "partial_bucket" `Quick test_partial_bucket
        ; Alcotest.test_case "zero_volume" `Quick test_zero_volume
        ] )
    ]
