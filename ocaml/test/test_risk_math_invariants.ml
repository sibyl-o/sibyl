open! Core
open Sibyl_contract.Instrument
open Sibyl_risk

let close = Alcotest.(check (float 1e-7))

let test_moment_shape () =
  (* Mean 3 and population variance 16 imply xi=(1-9/16)/2. *)
  let g = Option.value_exn (Cvar_gate.fit_gpd [| 1.; 1.; 1.; 1.; 11. |]) in
  close "positive heavy-tail shape" 0.21875 g.shape;
  close "mean recovered" 3. (g.scale /. (1. -. g.shape))

let test_pot_quantile () =
  List.iter [0.; 0.2; -0.2] ~f:(fun shape ->
    let gpd : Cvar_gate.gpd_params = { shape; scale = 0.01 } in
    let threshold = 0.02 in
    let at_threshold = Cvar_gate.var_gpd ~gpd ~threshold ~n_total:100
        ~n_exceed:10 ~confidence:0.9 in
    close "threshold survival equals observed exceedance frequency" threshold at_threshold;
    let var = Cvar_gate.var_gpd ~gpd ~threshold ~n_total:100
        ~n_exceed:10 ~confidence:0.95 in
    let tail_survival =
      if Float.equal shape 0. then Float.exp (-.(var -. threshold) /. gpd.scale)
      else Float.((1. +. shape *. (var -. threshold) /. gpd.scale) ** (-1. /. shape))
    in
    close "unconditional survival at VaR" 0.05 (0.1 *. tail_survival))

let test_ac_nonnegative () =
  let module Ac = Sibyl_trading.Almgren_chriss in
  List.iter [0.; 1e-6; 100.] ~f:(fun risk_aversion ->
    for total_quantity = 1 to 40 do
      let slices = Ac.schedule { Ac.default_config with risk_aversion }
          ~total_quantity ~n_steps:10 () in
      let total = List.fold slices ~init:0 ~f:(fun prev s ->
        Alcotest.(check bool) "nonnegative slice" true (s.quantity >= 0);
        Alcotest.(check bool) "remaining nonnegative" true (s.remaining >= 0);
        Alcotest.(check int) "cumulative consistent" (prev + s.quantity) s.cumulative;
        s.cumulative) in
      Alcotest.(check int) "quantity conserved" total_quantity total
    done)

let test_bvc_normal_cdf () =
  let b = Vpin.Bvc.create ~vol_window:10 in
  Vpin.Bvc.update_vol b ~price_change:(-1.);
  Vpin.Bvc.update_vol b ~price_change:1.;
  List.iter [0., 0.5; 1., 0.841344746068543; -1., 0.158655253931457;
             3., 0.998650101968370] ~f:(fun (price_change, expected) ->
    let buys, sells = Vpin.Bvc.classify b ~price_change ~volume:100 in
    close "normal CDF buy fraction" expected (buys /. 100.);
    close "volume conserved" 100. (buys +. sells))

let test_volume_bucket_overflow () =
  let config = { Vpin.default_config with bucket_volume = 100; n_buckets = 2 } in
  let t = Vpin.create ~config () in
  Vpin.update t ~price_cents:100 ~volume:250 ~side:(Some Buy);
  Alcotest.(check int) "two complete buckets" 2 t.bucket_count;
  close "carry 50 buys" 50. t.buy_volume;
  Vpin.update t ~price_cents:100 ~volume:50 ~side:(Some Sell);
  close "latest two buckets: all-buy and balanced" 0.5 (Vpin.vpin t);
  close "no unconsumed volume" 0. (t.buy_volume +. t.sell_volume)

let test_bucket_batch_invariance () =
  let config = { Vpin.default_config with bucket_volume = 100; n_buckets = 5 } in
  let run batches =
    let t = Vpin.create ~config () in
    List.iter batches ~f:(fun (volume, side) ->
      Vpin.update t ~price_cents:100 ~volume ~side:(Some side));
    t
  in
  let a = run [250, Buy; 50, Sell] in
  let b = run [100, Buy; 100, Buy; 50, Buy; 50, Sell] in
  close "same trades, different batching" (Vpin.vpin a) (Vpin.vpin b)

let test_invalid_bucket_volume () =
  let t = Vpin.create ~config:{ Vpin.default_config with bucket_volume = 0 } () in
  Alcotest.check_raises "reject a non-progressing bucket"
    (Invalid_argument "Vpin.update: bucket_volume must be positive")
    (fun () -> Vpin.update t ~price_cents:100 ~volume:1 ~side:(Some Buy))

let test_theta_time_direction () =
  let scenario = List.find_exn Stress_scenarios.standard_scenarios
      ~f:(fun s -> String.equal s.name "1-Day Theta") in
  let value side = Stress_scenarios.price_under_scenario ~spot:100. ~strike:100.
      ~tte:(30. /. 365.) ~vol:0.2 ~rate:0. ~option_type:Call ~quantity:1 ~side ~scenario in
  let current, shifted = value Buy in
  let short_current, short_shifted = value Sell in
  Alcotest.(check bool) "long call decays" true (shifted < current);
  Alcotest.(check int) "short theta is opposite" (current - shifted) (short_shifted - short_current);
  let params : Sibyl_pricing.Black_scholes.params =
    { spot=100.; strike=100.; tte=29./.365.; vol=0.2; rate=0.; option_type=Call } in
  let expected = match Sibyl_pricing.Black_scholes.price params with
    | Ok p -> Float.to_int (p *. 100.)
    | Error _ -> Alcotest.fail "valid reference parameters" in
  Alcotest.(check int) "29 days remain" expected shifted

let () =
  Alcotest.run "risk_math_invariants"
    [ "math", List.map
        [ "GPD moment shape", test_moment_shape
        ; "POT quantile survival", test_pot_quantile
        ; "AC nonnegative conservation", test_ac_nonnegative
        ; "BVC normal CDF", test_bvc_normal_cdf
        ; "volume bucket overflow", test_volume_bucket_overflow
        ; "volume batch invariance", test_bucket_batch_invariance
        ; "invalid bucket volume", test_invalid_bucket_volume
        ; "theta time direction", test_theta_time_direction ]
        ~f:(fun (name, f) -> Alcotest.test_case name `Quick f) ]
