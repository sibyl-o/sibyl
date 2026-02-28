(** Tests for math_utils.ml — norm_cdf, norm_pdf, and Nelder-Mead minimizer. *)

open Sibyl_pricing.Math_utils

(* ── Helpers ─────────────────────────────────── *)

let check_float msg ~tol expected actual =
  if Float.compare (Float.abs (expected -. actual)) tol > 0
  then
    Alcotest.failf
      "%s: expected %.8f, got %.8f (tol=%.1e)"
      msg expected actual tol

(* ── 1. Φ(0) = 0.5 ──────────────────────────── *)

let test_norm_cdf_zero () =
  check_float "Φ(0)" ~tol:1e-7 0.5 (norm_cdf 0.0)

(* ── 2. Symmetry: Φ(-x) = 1 - Φ(x) ─────────── *)

let test_norm_cdf_symmetry () =
  let x = 1.645 in
  let sum = norm_cdf x +. norm_cdf (-.x) in
  check_float "Φ(x)+Φ(-x)=1" ~tol:1e-7 1.0 sum

(* ── 3. Extreme negative → 0.0 ───────────────── *)

let test_norm_cdf_extreme_neg () =
  check_float "Φ(-10)" ~tol:1e-10 0.0 (norm_cdf (-10.0))

(* ── 4. Extreme positive → 1.0 ───────────────── *)

let test_norm_cdf_extreme_pos () =
  check_float "Φ(10)" ~tol:1e-10 1.0 (norm_cdf 10.0)

(* ── 5. Known values to 5 decimal accuracy ───── *)

let test_norm_cdf_known_values () =
  check_float "Φ(1)" ~tol:1e-5 0.84134 (norm_cdf 1.0);
  check_float "Φ(2)" ~tol:1e-5 0.97725 (norm_cdf 2.0);
  check_float "Φ(-1)" ~tol:1e-5 0.15866 (norm_cdf (-1.0))

(* ── 6. φ(0) = 1/√(2π) ──────────────────────── *)

let test_norm_pdf_peak () =
  check_float "φ(0)" ~tol:1e-6 0.398942 (norm_pdf 0.0)

(* ── 7. φ(-x) = φ(x) ────────────────────────── *)

let test_norm_pdf_symmetry () =
  let x = 2.5 in
  check_float "φ symmetry" ~tol:1e-10 (norm_pdf x) (norm_pdf (-.x))

(* ── 8. Nelder-Mead on Rosenbrock ────────────── *)
(* NOTE: This test requires minimize from Task 1 refactor *)

let test_minimize_rosenbrock () =
  let rosenbrock params =
    let x = params.(0) in
    let y = params.(1) in
    ((1.0 -. x) ** 2.0) +. (100.0 *. ((y -. (x *. x)) ** 2.0))
  in
  let result = minimize ~f:rosenbrock ~x0:[|0.0; 0.0|] ~max_iter:5000 ~tol:1e-8 () in
  check_float "x" ~tol:1e-3 1.0 result.(0);
  check_float "y" ~tol:1e-3 1.0 result.(1)

(* ── Runner ──────────────────────────────────── *)

let () =
  Alcotest.run
    "math_utils"
    [ ( "norm_cdf"
      , [ Alcotest.test_case "zero" `Quick test_norm_cdf_zero
        ; Alcotest.test_case "symmetry" `Quick test_norm_cdf_symmetry
        ; Alcotest.test_case "extreme_neg" `Quick test_norm_cdf_extreme_neg
        ; Alcotest.test_case "extreme_pos" `Quick test_norm_cdf_extreme_pos
        ; Alcotest.test_case "known_values" `Quick test_norm_cdf_known_values
        ] )
    ; ( "norm_pdf"
      , [ Alcotest.test_case "peak" `Quick test_norm_pdf_peak
        ; Alcotest.test_case "symmetry" `Quick test_norm_pdf_symmetry
        ] )
    ; ( "minimize"
      , [ Alcotest.test_case "rosenbrock" `Quick test_minimize_rosenbrock
        ] )
    ]
