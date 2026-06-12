(** Tests for {!Sibyl_pricing.Perp_math} + the perp.* kernel handlers.

    Golden values hand-computed from the corrected closed forms:
      funding_8h  = max(damp,prem)+min(-damp,prem)+i8h, clamp ±cap
      liq_lin     = entry*(1∓1/L)/(1∓mmr)        (long uses -, short uses +)
      liq_inv_lng = entry*(1+mmr)*L/(L+1)
      liq_inv_sht = entry*(1-mmr)*L/(L-1)
    Liquidation prices round conservatively toward mark (ceil long / floor short). *)

open! Core
module PM = Sibyl_pricing.Perp_math
module K = Sibyl_kernel.Handlers

(* ── funding ── *)

let test_funding_above_band () =
  (* prem = 50/10000 = 0.005 > damp 0.0005 => 0.005 - 0.0005 = 0.0045 *)
  match PM.deribit_funding_8h ~mark_cents:10050 ~index_cents:10000 ~damp:0.0005 ~interest_8h:0.0 ~cap:0.05 with
  | Some f -> Alcotest.(check (float 1e-9)) "above-band funding" 0.0045 f
  | None -> Alcotest.fail "expected Some"

let test_funding_dead_band () =
  (* |prem| = 0.0003 <= damp => exactly 0 *)
  match PM.deribit_funding_8h ~mark_cents:10003 ~index_cents:10000 ~damp:0.0005 ~interest_8h:0.0 ~cap:0.05 with
  | Some f -> Alcotest.(check (float 1e-12)) "dead-band funding = 0" 0.0 f
  | None -> Alcotest.fail "expected Some"

let test_funding_negative () =
  (* prem = -0.006 => -0.006 + 0.0005 = -0.0055 *)
  match PM.deribit_funding_8h ~mark_cents:9940 ~index_cents:10000 ~damp:0.0005 ~interest_8h:0.0 ~cap:0.05 with
  | Some f -> Alcotest.(check (float 1e-9)) "negative funding" (-0.0055) f
  | None -> Alcotest.fail "expected Some"

let test_funding_cap () =
  (* prem = 1.0 => 0.9995, clamped to cap 0.05 *)
  match PM.deribit_funding_8h ~mark_cents:20000 ~index_cents:10000 ~damp:0.0005 ~interest_8h:0.0 ~cap:0.05 with
  | Some f -> Alcotest.(check (float 1e-9)) "capped funding" 0.05 f
  | None -> Alcotest.fail "expected Some"

let test_funding_zero_index () =
  Alcotest.(check bool) "index=0 => None" true
    (Option.is_none (PM.deribit_funding_8h ~mark_cents:10050 ~index_cents:0 ~damp:0.0005 ~interest_8h:0.0 ~cap:0.05))

let test_funding_pnl_sign () =
  (* 0.0045 * 1,000,000c * 1 = 4500; long pays => -4500, short receives => +4500 *)
  Alcotest.(check int) "long pays" (-4500)
    (PM.funding_pnl_cents ~funding_8h:0.0045 ~notional_cents:1_000_000 ~hold_hours:8.0 ~is_long:true);
  Alcotest.(check int) "short receives" 4500
    (PM.funding_pnl_cents ~funding_8h:0.0045 ~notional_cents:1_000_000 ~hold_hours:8.0 ~is_long:false)

(* ── maintenance margin ── *)

let test_mm_rate () =
  Alcotest.(check (float 1e-12)) "size-tiered mmr" 0.006
    (PM.mm_rate ~mm_base:0.005 ~size_increment:0.0001 ~pos_coin:10.0)

(* ── liquidation: linear ── *)

let test_liq_linear () =
  (* long: 10000*0.9/0.995 = 9045.23 -> ceil 9046; short: 10000*1.1/1.005 = 10945.27 -> floor 10945 *)
  Alcotest.(check (option int)) "linear long" (Some 9046)
    (PM.liq_price_linear_cents ~entry_cents:10000 ~lev:10.0 ~mmr_eff:0.005 ~is_long:true);
  Alcotest.(check (option int)) "linear short" (Some 10945)
    (PM.liq_price_linear_cents ~entry_cents:10000 ~lev:10.0 ~mmr_eff:0.005 ~is_long:false)

(* ── liquidation: inverse ── *)

let test_liq_inverse () =
  (* long: 10000*1.005*10/11 = 9136.36 -> ceil 9137; short: 10000*0.995*10/9 = 11055.56 -> floor 11055 *)
  Alcotest.(check (option int)) "inverse long" (Some 9137)
    (PM.liq_price_inverse_cents ~entry_cents:10000 ~lev:10.0 ~mmr_eff:0.005 ~is_long:true);
  Alcotest.(check (option int)) "inverse short" (Some 11055)
    (PM.liq_price_inverse_cents ~entry_cents:10000 ~lev:10.0 ~mmr_eff:0.005 ~is_long:false)

let test_liq_inverse_short_singular () =
  Alcotest.(check (option int)) "inverse short L=1 => None" None
    (PM.liq_price_inverse_cents ~entry_cents:10000 ~lev:1.0 ~mmr_eff:0.005 ~is_long:false);
  Alcotest.(check (option int)) "inverse short L<1 => None" None
    (PM.liq_price_inverse_cents ~entry_cents:10000 ~lev:0.5 ~mmr_eff:0.005 ~is_long:false)

let test_liq_dispatch_matches () =
  Alcotest.(check (option int)) "dispatch Linear == linear fn"
    (PM.liq_price_linear_cents ~entry_cents:10000 ~lev:10.0 ~mmr_eff:0.005 ~is_long:true)
    (PM.liq_price_cents ~settlement:PM.Linear ~entry_cents:10000 ~lev:10.0 ~mmr_eff:0.005 ~is_long:true)

(* ── bankruptcy + distance ── *)

let test_bankruptcy_linear () =
  Alcotest.(check (option int)) "linear bankruptcy long" (Some 9000)
    (PM.bankruptcy_cents ~settlement:PM.Linear ~entry_cents:10000 ~lev:10.0 ~is_long:true);
  Alcotest.(check (option int)) "linear bankruptcy short" (Some 11000)
    (PM.bankruptcy_cents ~settlement:PM.Linear ~entry_cents:10000 ~lev:10.0 ~is_long:false)

let test_bankruptcy_inverse () =
  (* e*L/(L+1) = 9090.9 -> ceil 9091 ; e*L/(L-1) = 11111.1 -> floor 11111 *)
  Alcotest.(check (option int)) "inverse bankruptcy long" (Some 9091)
    (PM.bankruptcy_cents ~settlement:PM.Inverse ~entry_cents:10000 ~lev:10.0 ~is_long:true);
  Alcotest.(check (option int)) "inverse bankruptcy short" (Some 11111)
    (PM.bankruptcy_cents ~settlement:PM.Inverse ~entry_cents:10000 ~lev:10.0 ~is_long:false)

let test_liq_distance () =
  Alcotest.(check (float 1e-9)) "distance" 0.0954
    (PM.liq_distance_pct ~mark_cents:10000 ~liq_cents:9046)

(* ── fail-closed safety: undefined/degenerate inputs => None, never raise ── *)

let test_liq_safety_none () =
  let n msg v = Alcotest.(check (option int)) msg None v in
  (* mmr_eff >= 1 => non-positive/undefined long liq price => None (not Some<0) *)
  n "linear long mmr>=1"
    (PM.liq_price_linear_cents ~entry_cents:10000 ~lev:10.0 ~mmr_eff:1.5 ~is_long:true);
  n "linear long mmr=1 (inf)"
    (PM.liq_price_linear_cents ~entry_cents:10000 ~lev:10.0 ~mmr_eff:1.0 ~is_long:true);
  (* non-finite / non-physical leverage *)
  n "linear nan lev"
    (PM.liq_price_linear_cents ~entry_cents:10000 ~lev:Float.nan ~mmr_eff:0.005 ~is_long:true);
  n "inverse long lev=0"
    (PM.liq_price_inverse_cents ~entry_cents:10000 ~lev:0.0 ~mmr_eff:0.005 ~is_long:true);
  n "inverse long lev<0"
    (PM.liq_price_inverse_cents ~entry_cents:10000 ~lev:(-0.5) ~mmr_eff:0.005 ~is_long:true);
  n "inverse nan lev (long)"
    (PM.liq_price_inverse_cents ~entry_cents:10000 ~lev:Float.nan ~mmr_eff:0.005 ~is_long:true);
  n "inverse nan lev (short)"
    (PM.liq_price_inverse_cents ~entry_cents:10000 ~lev:Float.nan ~mmr_eff:0.005 ~is_long:false);
  (* inverse short at/near the L=1 singularity and at infinity: overflow => None, never raise *)
  n "inverse short lev=1+eps overflow"
    (PM.liq_price_inverse_cents ~entry_cents:10000 ~lev:(1.0 +. 1e-15) ~mmr_eff:0.005 ~is_long:false);
  n "inverse short lev=inf"
    (PM.liq_price_inverse_cents ~entry_cents:10000 ~lev:Float.infinity ~mmr_eff:0.005 ~is_long:false);
  n "inverse bankruptcy nan lev"
    (PM.bankruptcy_cents ~settlement:PM.Inverse ~entry_cents:10000 ~lev:Float.nan ~is_long:false)

let test_funding_pnl_non_finite () =
  Alcotest.(check int) "nan funding => 0" 0
    (PM.funding_pnl_cents ~funding_8h:Float.nan ~notional_cents:1_000_000 ~hold_hours:8.0 ~is_long:true);
  Alcotest.(check int) "inf funding => 0" 0
    (PM.funding_pnl_cents ~funding_8h:Float.infinity ~notional_cents:1_000_000 ~hold_hours:8.0 ~is_long:false)

(* ── kernel handlers via dispatch ── *)

let num j k = Yojson.Safe.Util.(member k j |> to_number)
let intf j k = Yojson.Safe.Util.(member k j |> to_int)
let unwrap = function
  | Ok x -> x
  | Error e -> Alcotest.failf "dispatch error: %s" e

let test_handler_funding () =
  let r = unwrap (K.dispatch "perp.funding" (`Assoc [ "mark_cents", `Int 10050; "index_cents", `Int 10000 ])) in
  Alcotest.(check (float 1e-9)) "funding_8h" 0.0045 (num r "funding_8h")

let test_handler_funding_zero_index_errors () =
  Alcotest.(check bool) "index=0 => error" true
    (Result.is_error (K.dispatch "perp.funding" (`Assoc [ "mark_cents", `Int 10050; "index_cents", `Int 0 ])))

let test_handler_liq_assess () =
  let r =
    unwrap
      (K.dispatch "perp.liq_assess"
         (`Assoc
           [ "settlement", `String "linear"
           ; "entry_cents", `Int 10000
           ; "mark_cents", `Int 10000
           ; "lev", `Float 10.0
           ; "mm_base", `Float 0.005
           ]))
  in
  Alcotest.(check int) "liq_cents" 9046 (intf r "liq_cents");
  Alcotest.(check (float 1e-9)) "liq_distance_pct" 0.0954 (num r "liq_distance_pct")

let test_handler_liq_assess_extreme_lev_no_raise () =
  (* A degenerate leverage must NOT raise out of the kernel; assess returns Ok
     with liq_cents null (None => caller sources the exchange value). *)
  match
    K.dispatch "perp.liq_assess"
      (`Assoc
        [ "settlement", `String "inverse"
        ; "entry_cents", `Int 10000
        ; "mark_cents", `Int 10000
        ; "lev", `Float 1e308
        ; "is_long", `Bool false
        ])
  with
  | Error e -> Alcotest.failf "extreme lev should not error/raise: %s" e
  | Ok r ->
    Alcotest.(check bool) "liq_cents null for degenerate lev" true
      (match Yojson.Safe.Util.member "liq_cents" r with `Null -> true | _ -> false)

let () =
  Alcotest.run "Perp_math"
    [ ( "funding"
      , [ Alcotest.test_case "above_band" `Quick test_funding_above_band
        ; Alcotest.test_case "dead_band" `Quick test_funding_dead_band
        ; Alcotest.test_case "negative" `Quick test_funding_negative
        ; Alcotest.test_case "cap" `Quick test_funding_cap
        ; Alcotest.test_case "zero_index" `Quick test_funding_zero_index
        ; Alcotest.test_case "pnl_sign" `Quick test_funding_pnl_sign
        ; Alcotest.test_case "pnl_non_finite" `Quick test_funding_pnl_non_finite
        ] )
    ; ( "liquidation"
      , [ Alcotest.test_case "mm_rate" `Quick test_mm_rate
        ; Alcotest.test_case "linear" `Quick test_liq_linear
        ; Alcotest.test_case "inverse" `Quick test_liq_inverse
        ; Alcotest.test_case "inverse_short_singular" `Quick test_liq_inverse_short_singular
        ; Alcotest.test_case "dispatch_matches" `Quick test_liq_dispatch_matches
        ; Alcotest.test_case "bankruptcy_linear" `Quick test_bankruptcy_linear
        ; Alcotest.test_case "bankruptcy_inverse" `Quick test_bankruptcy_inverse
        ; Alcotest.test_case "safety_none" `Quick test_liq_safety_none
        ; Alcotest.test_case "distance" `Quick test_liq_distance
        ] )
    ; ( "kernel_handlers"
      , [ Alcotest.test_case "perp.funding" `Quick test_handler_funding
        ; Alcotest.test_case "perp.funding_zero_index" `Quick test_handler_funding_zero_index_errors
        ; Alcotest.test_case "perp.liq_assess" `Quick test_handler_liq_assess
        ; Alcotest.test_case "perp.liq_assess extreme lev no raise" `Quick
            test_handler_liq_assess_extreme_lev_no_raise
        ] )
    ]
