(** Tests for Greeks record operations — aggregation, scaling, portfolio math. *)

open Sibyl_contract.Greeks

(* ── Helpers ─────────────────────────────────── *)

let check_float msg ~tol expected actual =
  if Float.compare (Float.abs (expected -. actual)) tol > 0
  then Alcotest.failf "%s: expected %.6f, got %.6f" msg expected actual

let feq a b = Float.compare a b = 0

(* ── Zero ────────────────────────────────────── *)

let test_zero () =
  Alcotest.(check bool) "zero delta" true (feq zero.delta 0.0);
  Alcotest.(check bool) "zero gamma" true (feq zero.gamma 0.0);
  Alcotest.(check bool) "zero theta" true (feq zero.theta 0.0);
  Alcotest.(check bool) "zero vega" true (feq zero.vega 0.0);
  Alcotest.(check bool) "zero rho" true (feq zero.rho 0.0)

(* ── Scale ───────────────────────────────────── *)

let test_scale () =
  let g = { delta = 0.5; gamma = 0.02; theta = -0.05; vega = 10.0; rho = 1.0 } in
  let scaled = scale g 3.0 in
  check_float "scaled delta" ~tol:1e-10 1.5 scaled.delta;
  check_float "scaled gamma" ~tol:1e-10 0.06 scaled.gamma;
  check_float "scaled theta" ~tol:1e-10 (-0.15) scaled.theta;
  check_float "scaled vega" ~tol:1e-10 30.0 scaled.vega;
  check_float "scaled rho" ~tol:1e-10 3.0 scaled.rho

let test_scale_zero () =
  let g = { delta = 0.5; gamma = 0.02; theta = -0.05; vega = 10.0; rho = 1.0 } in
  let scaled = scale g 0.0 in
  check_float "zero-scaled delta" ~tol:1e-10 0.0 scaled.delta;
  check_float "zero-scaled vega" ~tol:1e-10 0.0 scaled.vega

(* ── Add ─────────────────────────────────────── *)

let test_add () =
  let a = { delta = 0.5; gamma = 0.02; theta = -0.05; vega = 10.0; rho = 1.0 } in
  let b = { delta = -0.3; gamma = 0.01; theta = -0.03; vega = 5.0; rho = -0.5 } in
  let result = add a b in
  check_float "added delta" ~tol:1e-10 0.2 result.delta;
  check_float "added gamma" ~tol:1e-10 0.03 result.gamma;
  check_float "added theta" ~tol:1e-10 (-0.08) result.theta;
  check_float "added vega" ~tol:1e-10 15.0 result.vega;
  check_float "added rho" ~tol:1e-10 0.5 result.rho

(* ── Sum ─────────────────────────────────────── *)

let test_sum_empty () =
  let result = sum [] in
  check_float "empty sum delta" ~tol:1e-10 0.0 result.delta

let test_sum_portfolio () =
  let positions =
    [ { delta = 0.5; gamma = 0.02; theta = -0.05; vega = 10.0; rho = 1.0 }
    ; { delta = -0.3; gamma = 0.01; theta = -0.03; vega = 5.0; rho = -0.5 }
    ; { delta = 0.1; gamma = 0.005; theta = -0.01; vega = 2.0; rho = 0.2 }
    ]
  in
  let result = sum positions in
  check_float "portfolio delta" ~tol:1e-10 0.3 result.delta;
  check_float "portfolio gamma" ~tol:1e-10 0.035 result.gamma;
  check_float "portfolio vega" ~tol:1e-10 17.0 result.vega

(* ── Negate ──────────────────────────────────── *)

let test_negate () =
  let g = { delta = 0.5; gamma = 0.02; theta = -0.05; vega = 10.0; rho = 1.0 } in
  let neg = negate g in
  check_float "negated delta" ~tol:1e-10 (-0.5) neg.delta;
  check_float "negated theta" ~tol:1e-10 0.05 neg.theta

let test_negate_add_zero () =
  let g = { delta = 0.5; gamma = 0.02; theta = -0.05; vega = 10.0; rho = 1.0 } in
  let result = add g (negate g) in
  check_float "self-cancel delta" ~tol:1e-10 0.0 result.delta;
  check_float "self-cancel vega" ~tol:1e-10 0.0 result.vega

(* ── to_string ───────────────────────────────── *)

let test_to_string () =
  let g = { delta = 0.5; gamma = 0.02; theta = -0.05; vega = 10.0; rho = 1.0 } in
  let s = to_string g in
  Alcotest.(check bool) "contains content" true (String.length s > 0)

(* ── Test runner ─────────────────────────────── *)

let () =
  Alcotest.run
    "greeks"
    [ ( "zero"
      , [ Alcotest.test_case "zero" `Quick test_zero ] )
    ; ( "scale"
      , [ Alcotest.test_case "scale" `Quick test_scale
        ; Alcotest.test_case "scale_zero" `Quick test_scale_zero
        ] )
    ; ( "add"
      , [ Alcotest.test_case "add" `Quick test_add ] )
    ; ( "sum"
      , [ Alcotest.test_case "empty" `Quick test_sum_empty
        ; Alcotest.test_case "portfolio" `Quick test_sum_portfolio
        ] )
    ; ( "negate"
      , [ Alcotest.test_case "negate" `Quick test_negate
        ; Alcotest.test_case "self_cancel" `Quick test_negate_add_zero
        ] )
    ; ( "display"
      , [ Alcotest.test_case "to_string" `Quick test_to_string ] )
    ]
