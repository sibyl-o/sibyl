(** Tests for {!Sibyl_pricing.Futures_curve} + {!Sibyl_pricing.Calendar_spread}
    and the futures.* kernel handlers. Golden values are from the closed forms:
      roll_yield = ln(F_near/F_far) * 365 / (T_far - T_near)
      F(T) = S * e^((r-q)T),  spread_fair = F(T1) - F(T2),  slope = (r-q)(T1-T2) *)

open! Core
module FC = Sibyl_pricing.Futures_curve
module CS = Sibyl_pricing.Calendar_spread
module K = Sibyl_kernel.Handlers

(* ── Futures_curve.roll_yield_ann ── *)

(* near=5000 far=5050 over 30d: ln(5000/5050)*365/30 = -ln(1.01)*365/30 = -0.121062 *)
let test_roll_yield_contango () =
  match FC.roll_yield_ann ~near_cents:5000 ~far_cents:5050 ~near_days:10 ~far_days:40 with
  | None -> Alcotest.fail "expected Some"
  | Some ry ->
    Alcotest.(check (float 1e-4)) "roll yield (contango)" (-0.121062) ry;
    Alcotest.(check bool) "regime contango" true
      (FC.equal_regime (FC.regime_of ~near_cents:5000 ~far_cents:5050) FC.Contango)

let test_roll_yield_backwardation () =
  match FC.roll_yield_ann ~near_cents:5050 ~far_cents:5000 ~near_days:10 ~far_days:40 with
  | None -> Alcotest.fail "expected Some"
  | Some ry ->
    Alcotest.(check (float 1e-4)) "roll yield (backwardation)" 0.121062 ry;
    Alcotest.(check bool) "regime backwardation" true
      (FC.equal_regime (FC.regime_of ~near_cents:5050 ~far_cents:5000) FC.Backwardation)

let test_roll_yield_degenerate () =
  Alcotest.(check bool) "far_days<=near_days => None" true
    (Option.is_none (FC.roll_yield_ann ~near_cents:5000 ~far_cents:5050 ~near_days:40 ~far_days:40));
  Alcotest.(check bool) "non-positive price => None" true
    (Option.is_none (FC.roll_yield_ann ~near_cents:0 ~far_cents:5050 ~near_days:10 ~far_days:40))

(* ── Calendar_spread ── *)

let t1 = 30.0 /. 365.0
let t2 = 120.0 /. 365.0

(* spot=5000, r-q=0.03: F(30/365)-F(120/365) = 5012.34 - 5049.56 = -37.2 -> -37 *)
let test_spread_fair () =
  match
    CS.spread_fair_cents ~spot_cents:5000 ~rate:0.05 ~div_yield:0.02 ~t1_years:t1 ~t2_years:t2
  with
  | None -> Alcotest.fail "expected Some"
  | Some fair -> Alcotest.(check int) "fair_cents (contango => negative)" (-37) fair

let test_spread_slope () =
  let s = CS.slope ~rate:0.05 ~div_yield:0.02 ~t1_years:t1 ~t2_years:t2 in
  Alcotest.(check (float 1e-6)) "slope = (r-q)(T1-T2)" (-0.00739726) s

let test_spread_degenerate () =
  Alcotest.(check bool) "t1>=t2 => None" true
    (Option.is_none
       (CS.spread_fair_cents ~spot_cents:5000 ~rate:0.05 ~div_yield:0.02 ~t1_years:0.5 ~t2_years:0.5));
  Alcotest.(check bool) "spot<=0 => None" true
    (Option.is_none
       (CS.spread_fair_cents ~spot_cents:0 ~rate:0.05 ~div_yield:0.02 ~t1_years:t1 ~t2_years:t2))

(* ── kernel handlers via dispatch ── *)

let num j k = Yojson.Safe.Util.(member k j |> to_number)
let str j k = Yojson.Safe.Util.(member k j |> to_string)
let intf j k = Yojson.Safe.Util.(member k j |> to_int)
let unwrap = function
  | Ok x -> x
  | Error e -> Alcotest.failf "dispatch error: %s" e

let test_handler_carry () =
  let r =
    unwrap
      (K.dispatch "futures.carry"
         (`Assoc
           [ "near_cents", `Int 5050
           ; "far_cents", `Int 5000
           ; "near_days", `Int 10
           ; "far_days", `Int 40
           ]))
  in
  Alcotest.(check string) "regime" "backwardation" (str r "regime");
  Alcotest.(check bool) "roll_yield_ann>0" true Float.(num r "roll_yield_ann" > 0.0)

let test_handler_spread () =
  let r =
    unwrap
      (K.dispatch "futures.spread_fairvalue"
         (`Assoc
           [ "spot_cents", `Int 5000
           ; "r_bps", `Int 500
           ; "q_bps", `Int 200
           ; "t1_days", `Int 30
           ; "t2_days", `Int 120
           ]))
  in
  Alcotest.(check int) "fair_cents" (-37) (intf r "fair_cents");
  Alcotest.(check bool) "slope<0" true Float.(num r "slope" < 0.0)

let test_handler_degenerate_errors () =
  Alcotest.(check bool) "carry far<=near errors" true
    (Result.is_error
       (K.dispatch "futures.carry"
          (`Assoc
            [ "near_cents", `Int 5000
            ; "far_cents", `Int 5050
            ; "near_days", `Int 40
            ; "far_days", `Int 40
            ])));
  Alcotest.(check bool) "spread t1>=t2 errors" true
    (Result.is_error
       (K.dispatch "futures.spread_fairvalue"
          (`Assoc [ "spot_cents", `Int 5000; "t1_days", `Int 120; "t2_days", `Int 30 ])))

let () =
  Alcotest.run "Futures term-structure"
    [ ( "roll_yield"
      , [ Alcotest.test_case "contango" `Quick test_roll_yield_contango
        ; Alcotest.test_case "backwardation" `Quick test_roll_yield_backwardation
        ; Alcotest.test_case "degenerate" `Quick test_roll_yield_degenerate
        ] )
    ; ( "calendar_spread"
      , [ Alcotest.test_case "fair_value" `Quick test_spread_fair
        ; Alcotest.test_case "slope" `Quick test_spread_slope
        ; Alcotest.test_case "degenerate" `Quick test_spread_degenerate
        ] )
    ; ( "kernel_handlers"
      , [ Alcotest.test_case "futures.carry" `Quick test_handler_carry
        ; Alcotest.test_case "futures.spread_fairvalue" `Quick test_handler_spread
        ; Alcotest.test_case "degenerate_errors" `Quick test_handler_degenerate_errors
        ] )
    ]
