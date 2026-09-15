open! Core

module Svi = Sibyl_pricing.Vol_surface
module Local = Sibyl_pricing.Local_vol

let wing : Svi.params =
  { a = 0.04; b = 0.2; rho = -0.5; m = 0.0; sigma = 0.1 }

let test_dupire_wing () =
  (* Hand-calculated with analytic SVI derivatives and Gatheral/Jacquier
     equation (2.1): w=0.1332455532033676, g=0.32292005102281146.
     The implementation uses a finite-difference stencil, hence 1e-5. *)
  match Local.local_vol wing ~log_moneyness:(-0.3) ~tte:0.5 with
  | None -> Alcotest.fail "valid wing was rejected"
  | Some v -> Alcotest.(check (float 1e-5)) "Dupire wing" 0.9084349905100509 v

let test_negative_density_rejected () =
  let params : Svi.params =
    { a = -0.05226328914654932; b = 0.45871895136342977
    ; rho = -0.25822495120387534; m = 0.0; sigma = 0.03482426161663597 }
  in
  (* w=0.1146971>0, but analytic g=-0.1786806: no local variance exists. *)
  Alcotest.(check bool) "negative density rejected" true
    (Option.is_none (Local.local_vol params ~log_moneyness:0.48900615540170156 ~tte:0.5))

let test_invalid_interpolated_variance () =
  List.iter [ { wing with a = -1.0 }; { wing with a = Float.nan } ] ~f:(fun params ->
    Alcotest.(check bool) "invalid variance is absent, never zero or NaN" true
      (Option.is_none (Svi.interpolate_vol params ~log_moneyness:0.0 ~tte:0.5)));
  List.iter [ Float.nan; Float.infinity ] ~f:(fun tte ->
    Alcotest.(check bool) "nonfinite maturity rejected" true
      (Option.is_none (Svi.interpolate_vol wing ~log_moneyness:0.0 ~tte)))

let test_invalid_local_variance () =
  Alcotest.(check bool) "nonfinite surface rejected" true
    (Option.is_none (Local.local_vol { wing with a = Float.nan }
                      ~log_moneyness:0.0 ~tte:0.5))

let conflicting_points scale =
  List.init 6 ~f:(fun i ->
    Svi.{ strike = 100.0; tte_years = 0.5
        ; iv = (if i mod 2 = 0 then 0.1 else 0.5) *. Float.sqrt scale
        ; log_moneyness = 0.0 })

let test_fit_error_is_relative_rmse () =
  (* At one strike w alternates .005/.125, so even the best fit has
     RMSE/mean = .06/.065 = 92.3%, far above the documented 15% bar.
     Scaling all variances cannot make that relative error acceptable. *)
  List.iter [ 0.1; 1.0; 10.0 ] ~f:(fun scale ->
    Alcotest.(check bool) "inconsistent quotes rejected at every scale" true
      (Option.is_none (Svi.fit (conflicting_points scale) ~spot:100.0)))

let test_invalid_fit_inputs () =
  List.iter [ Float.nan; -0.5 ] ~f:(fun tte_years ->
    let points = List.map (conflicting_points 1.0) ~f:(fun p ->
      { p with tte_years; iv = 0.25 }) in
    Alcotest.(check bool) "invalid observation rejected" true
      (Option.is_none (Svi.fit points ~spot:100.0)))

let test_mispricing_scores_use_variance_units () =
  let expiry = Date.to_string (Date.add_days (Date.today ~zone:Time_float.Zone.utc) 30) in
  let ivs = [| 0.25; 0.27; 0.24; 0.26; 0.25; 0.28; 0.24 |] in
  let contracts = List.init 7 ~f:(fun i ->
    Sibyl_ipc.Message.
      { occ_symbol = sprintf "AUDIT%d" i; underlying = "AUDIT"
      ; strike = 85.0 +. Float.of_int (i * 5); expiry; contract_type = "call"
      ; bid = 1.0; ask = 1.1; last = 1.05; volume = 100; oi = 100
      ; iv = ivs.(i); delta = 0.5; gamma = 0.01; theta = -0.01; vega = 0.1 }) in
  let surface = Sibyl_trading.Live_surface.calibrate_underlying
      ~underlying:"AUDIT" ~spot:100.0 ~contracts in
  Alcotest.(check int) "all observations scored" 7 (List.length surface.contracts);
  Alcotest.(check bool) "nonzero residual fixture" true Float.(surface.fit_mse > 1e-12);
  let mean_square = List.fold surface.contracts ~init:0.0 ~f:(fun total c ->
      total +. c.zscore *. c.zscore) /. 7.0 in
  (* Residuals divided by their own RMSE must have mean square one.
     This identity fails when IV differences are divided by variance RMSE. *)
  Alcotest.(check (float 1e-8)) "dimensionless residual normalization" 1.0 mean_square

let test_published_iv_does_not_resurrect_expired_contract () =
  let yesterday = Date.to_string (Date.add_days (Date.today ~zone:Time_float.Zone.utc) (-1)) in
  List.iter [ yesterday; "not-a-date" ] ~f:(fun expiry ->
    let c : Sibyl_ipc.Message.options_chain_contract =
      { occ_symbol = "EXPIRED"; underlying = "AUDIT"; strike = 100.0
      ; expiry; contract_type = "call"; bid = 1.0; ask = 1.1; last = 1.05
      ; volume = 1; oi = 1; iv = 0.25; delta = 0.5; gamma = 0.01
      ; theta = -0.01; vega = 0.1 }
    in
    Alcotest.(check bool) "published IV still needs positive known maturity" true
      (Option.is_none (Sibyl_trading.Live_surface.effective_iv ~spot:100.0 ~rate:0.05 c)))

let () =
  Alcotest.run "surface math audit"
    [ "regressions",
      [ Alcotest.test_case "Dupire wing density" `Quick test_dupire_wing
      ; Alcotest.test_case "negative butterfly density" `Quick test_negative_density_rejected
      ; Alcotest.test_case "invalid SVI variance" `Quick test_invalid_interpolated_variance
      ; Alcotest.test_case "invalid local variance" `Quick test_invalid_local_variance
      ; Alcotest.test_case "relative fit error" `Quick test_fit_error_is_relative_rmse
      ; Alcotest.test_case "invalid fit observations" `Quick test_invalid_fit_inputs
      ; Alcotest.test_case "mispricing score units" `Quick test_mispricing_scores_use_variance_units
      ; Alcotest.test_case "expired published IV" `Quick test_published_iv_does_not_resurrect_expired_contract
      ] ]
