(** Tests for SVI surface fitting via Nelder-Mead. *)

open! Core

(* ── Test 1: Nelder-Mead on simple quadratic ─── *)

let test_minimize_quadratic () =
  (* Minimize f(x,y) = (x-3)^2 + (y+1)^2, optimum at (3, -1) *)
  let f x = ((x.(0) -. 3.0) ** 2.0) +. ((x.(1) +. 1.0) ** 2.0) in
  let result = Sibyl_pricing.Vol_surface.minimize ~f ~x0:[| 0.0; 0.0 |] () in
  Alcotest.(check (float 0.01)) "x" 3.0 result.(0);
  Alcotest.(check (float 0.01)) "y" (-1.0) result.(1)

(* ── Test 2: Recover known SVI from synthetic data ── *)

let test_fit_known_svi () =
  let known : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.1; rho = -0.3; m = 0.0; sigma = 0.1 }
  in
  let spot = 100.0 in
  let strikes = [ 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0 ] in
  let tte = 0.5 in
  let points =
    List.map strikes ~f:(fun strike ->
      let k = Float.log (strike /. spot) in
      let w = Sibyl_pricing.Vol_surface.total_variance known k in
      let iv = Float.sqrt (w /. tte) in
      Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv; log_moneyness = k })
  in
  match Sibyl_pricing.Vol_surface.fit points ~spot with
  | None -> Alcotest.fail "fit returned None"
  | Some p ->
    (* Check ATM total variance matches *)
    let w_known = Sibyl_pricing.Vol_surface.total_variance known 0.0 in
    let w_fit = Sibyl_pricing.Vol_surface.total_variance p 0.0 in
    Alcotest.(check (float 0.01)) "atm_w" w_known w_fit

(* ── Test 3: Too few points returns None ── *)

let test_fit_too_few_points () =
  let points = [
    Sibyl_pricing.Vol_surface.{ strike = 100.0; tte_years = 0.5; iv = 0.3; log_moneyness = 0.0 }
  ] in
  match Sibyl_pricing.Vol_surface.fit points ~spot:100.0 with
  | None -> ()
  | Some _ -> Alcotest.fail "should return None for < 6 points"

(* ── Test 4: Constraints enforced ── *)

let test_fit_constraints () =
  (* b should always be > 0, |rho| < 1, sigma > 0 *)
  let spot = 100.0 in
  let tte = 0.5 in
  let strikes = [ 70.0; 80.0; 90.0; 95.0; 100.0; 105.0; 110.0; 120.0; 130.0 ] in
  let points =
    List.map strikes ~f:(fun strike ->
      let k = Float.log (strike /. spot) in
      let iv = 0.3 +. (0.1 *. Float.abs k) in  (* simple smile *)
      Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv; log_moneyness = k })
  in
  match Sibyl_pricing.Vol_surface.fit points ~spot with
  | None -> ()  (* acceptable *)
  | Some p ->
    Alcotest.(check bool) "b > 0" true Float.(p.b > 0.0);
    Alcotest.(check bool) "|rho| < 1" true Float.(Float.abs p.rho < 1.0);
    Alcotest.(check bool) "sigma > 0" true Float.(p.sigma > 0.0)

(* ── Test 5: ATM IV roundtrip ── *)

let test_fit_atm_roundtrip () =
  let spot = 100.0 in
  let tte = 0.25 in
  let target_atm_iv = 0.25 in
  let strikes = [ 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0 ] in
  let points =
    List.map strikes ~f:(fun strike ->
      let k = Float.log (strike /. spot) in
      (* Flat smile at target iv *)
      Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv = target_atm_iv; log_moneyness = k })
  in
  match Sibyl_pricing.Vol_surface.fit points ~spot with
  | None -> Alcotest.fail "fit returned None for flat smile"
  | Some p ->
    (match Sibyl_pricing.Vol_surface.interpolate_vol p ~log_moneyness:0.0 ~tte with
     | None -> Alcotest.fail "interpolate returned None"
     | Some iv ->
       Alcotest.(check (float 0.02)) "atm iv" target_atm_iv iv)

(* ── Test 6: Nelder-Mead with Rosenbrock (harder) ── *)

let test_minimize_rosenbrock () =
  (* Rosenbrock: f(x,y) = (1-x)^2 + 100*(y-x^2)^2, optimum at (1, 1) *)
  let f x =
    let a = 1.0 -. x.(0) in
    let b = x.(1) -. (x.(0) *. x.(0)) in
    (a *. a) +. (100.0 *. b *. b)
  in
  let result = Sibyl_pricing.Vol_surface.minimize ~f ~x0:[| -1.0; 1.0 |]
    ~max_iter:5000 () in
  Alcotest.(check (float 0.1)) "x" 1.0 result.(0);
  Alcotest.(check (float 0.1)) "y" 1.0 result.(1)

(* ── Test 7: Empty points returns None ── *)

let test_fit_empty () =
  match Sibyl_pricing.Vol_surface.fit [] ~spot:100.0 with
  | None -> ()
  | Some _ -> Alcotest.fail "should return None for empty points"

(* ── Test 8: Skewed smile recovers negative rho ── *)

let test_fit_negative_rho () =
  let known : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.15; rho = -0.5; m = -0.05; sigma = 0.15 }
  in
  let spot = 100.0 in
  let tte = 0.5 in
  let strikes = [ 75.0; 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0; 125.0 ] in
  let points =
    List.map strikes ~f:(fun strike ->
      let k = Float.log (strike /. spot) in
      let w = Sibyl_pricing.Vol_surface.total_variance known k in
      let iv = Float.sqrt (w /. tte) in
      Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv; log_moneyness = k })
  in
  match Sibyl_pricing.Vol_surface.fit points ~spot with
  | None -> Alcotest.fail "fit returned None"
  | Some p ->
    Alcotest.(check bool) "rho negative" true Float.(p.rho < 0.0)

(* ── Test: fit_diagnostics fields populated ── *)
let test_fit_diagnostics_populated () =
  let known : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.1; rho = -0.3; m = 0.0; sigma = 0.1 }
  in
  let spot = 100.0 in
  let tte = 0.5 in
  let strikes = [ 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0 ] in
  let points = List.map strikes ~f:(fun strike ->
    let k = Float.log (strike /. spot) in
    let w = Sibyl_pricing.Vol_surface.total_variance known k in
    let iv = Float.sqrt (w /. tte) in
    Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv; log_moneyness = k }) in
  match Sibyl_pricing.Vol_surface.fit_with_diagnostics points ~spot with
  | None -> Alcotest.fail "fit_with_diagnostics returned None"
  | Some (_p, diag) ->
    Alcotest.(check bool) "mse >= 0" true Float.(diag.mse >= 0.0);
    Alcotest.(check bool) "max_abs >= 0" true Float.(diag.max_abs_error >= 0.0);
    Alcotest.(check bool) "butterfly >= 0" true (diag.butterfly_violations >= 0);
    Alcotest.(check string) "method" "nelder_mead" diag.fit_method

(* ── Test: zero butterfly violations on well-behaved params ── *)
let test_fit_diagnostics_no_butterfly () =
  let known : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.1; rho = -0.3; m = 0.0; sigma = 0.1 }
  in
  let spot = 100.0 in
  let tte = 0.5 in
  let strikes = [ 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0 ] in
  let points = List.map strikes ~f:(fun strike ->
    let k = Float.log (strike /. spot) in
    let w = Sibyl_pricing.Vol_surface.total_variance known k in
    let iv = Float.sqrt (w /. tte) in
    Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv; log_moneyness = k }) in
  match Sibyl_pricing.Vol_surface.fit_with_diagnostics points ~spot with
  | None -> Alcotest.fail "fit returned None"
  | Some (_, diag) ->
    Alcotest.(check bool) "no butterfly violations" true (diag.butterfly_violations = 0)

(* ── Test: total_variance_slope at ATM ── *)
let test_total_variance_slope_atm () =
  let p : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.1; rho = -0.3; m = 0.0; sigma = 0.1 }
  in
  let slope = Sibyl_pricing.Vol_surface.total_variance_slope p 0.0 in
  let expected = p.b *. p.rho in
  Alcotest.(check (float 0.001)) "ATM slope = b*rho" expected slope

(* ── Test: total_variance_slope numerical check ── *)
let test_total_variance_slope_numerical () =
  let p : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.15; rho = -0.5; m = -0.05; sigma = 0.15 }
  in
  let k = 0.1 in
  let dk = 1e-6 in
  let numerical = (Sibyl_pricing.Vol_surface.total_variance p (k +. dk)
                   -. Sibyl_pricing.Vol_surface.total_variance p (k -. dk))
                  /. (2.0 *. dk) in
  let analytical = Sibyl_pricing.Vol_surface.total_variance_slope p k in
  Alcotest.(check (float 1e-4)) "analytical = numerical" numerical analytical

(* ── Runner ── *)

let () =
  Alcotest.run
    "vol_surface_fit"
    [ ( "minimize"
      , [ Alcotest.test_case "quadratic" `Quick test_minimize_quadratic
        ; Alcotest.test_case "rosenbrock" `Quick test_minimize_rosenbrock
        ] )
    ; ( "fit"
      , [ Alcotest.test_case "known_svi" `Quick test_fit_known_svi
        ; Alcotest.test_case "too_few" `Quick test_fit_too_few_points
        ; Alcotest.test_case "constraints" `Quick test_fit_constraints
        ; Alcotest.test_case "atm_roundtrip" `Quick test_fit_atm_roundtrip
        ; Alcotest.test_case "empty" `Quick test_fit_empty
        ; Alcotest.test_case "negative_rho" `Quick test_fit_negative_rho
        ] )
    ; ( "diagnostics"
      , [ Alcotest.test_case "fields_populated" `Quick test_fit_diagnostics_populated
        ; Alcotest.test_case "no_butterfly" `Quick test_fit_diagnostics_no_butterfly
        ; Alcotest.test_case "slope_atm" `Quick test_total_variance_slope_atm
        ; Alcotest.test_case "slope_numerical" `Quick test_total_variance_slope_numerical
        ] )
    ]
