open! Core
open Sibyl_contract.Instrument
open Sibyl_risk

let close = Alcotest.(check (float 1e-7))

let test_moment_shape () =
  (* Mean 3 and population variance 16 imply xi=(1-9/16)/2. *)
  let g = Option.value_exn (Cvar_gate.fit_gpd [| 1.; 1.; 1.; 1.; 11. |]) in
  close "positive heavy-tail shape" 0.21875 g.shape;
  close "mean recovered" 3. (g.scale /. (1. -. g.shape))

let test_shape_and_scale_stay_consistent_when_the_clamp_bites () =
  (* The docstring's identity is sigma = mean * (1 - xi). An earlier ordering
     clamped xi and kept a sigma derived from the UNCLAMPED one, so the pair it
     returned was not a GPD fit. Asserted as the IDENTITY rather than as five
     expected numbers: a literal would go stale the day the clamp bound moves,
     and would not say what was wrong.

     These sets are not exotic. Exceedances are losses just past a high
     quantile, so they cluster, and clustering is what drives mean^2/var up and
     the raw xi below -0.5. The last row returned a scale 20917x the consistent
     one before this fix. *)
  List.iter
    [ [| 1.; 1.; 1.; 1.; 11. |]          (* xi +0.219, clamp does NOT bite *)
    ; [| 1.; 2.; 3.; 4.; 5. |]           (* xi -1.75 *)
    ; [| 1.; 1.; 1.; 1.; 1.1 |]          (* xi -324.6 *)
    ; [| 0.02; 0.021; 0.0205; 0.0202; 0.0208 |]  (* xi -1544.5 *)
    ; [| 0.01; 0.01; 0.01; 0.01; 0.0101 |]       (* xi -31374.6 *)
    ]
    ~f:(fun exceedances ->
      let g = Option.value_exn (Cvar_gate.fit_gpd exceedances) in
      let n = Float.of_int (Array.length exceedances) in
      let mean = Array.fold exceedances ~init:0.0 ~f:( +. ) /. n in
      Alcotest.(check bool) "shape stays inside the clamp" true
        Float.(g.shape >= -0.5 && g.shape <= 2.0);
      (* The identity, evaluated against whatever shape the clamp produced. *)
      close "sigma = mean * (1 - xi) for the SHAPE ACTUALLY RETURNED"
        (mean *. (1. -. g.shape)) g.scale);
  (* And the specific magnitude that made this worth finding: the old ordering
     returned 314.38 here against a consistent 0.01503. *)
  let g = Option.value_exn (Cvar_gate.fit_gpd [| 0.01; 0.01; 0.01; 0.01; 0.0101 |]) in
  Alcotest.(check bool)
    "a tightly clustered loss cluster does not produce a scale 20000x its own mean"
    true
    Float.(g.scale < 0.1)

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
  (* Refused at CONSTRUCTION, not on a tick. An earlier revision raised inside
     `update` — after `Bvc.update_vol` had stirred the volatility window and
     `t.last_price` had already moved — so a caught exception left the
     estimator with a baseline that no volume was attributed to, on the
     trading path. *)
  Alcotest.check_raises "reject a non-progressing bucket at create"
    (Invalid_argument "Vpin.create: bucket_volume must be positive")
    (fun () -> ignore (Vpin.create ~config:{ Vpin.default_config with bucket_volume = 0 } ()));
  Alcotest.check_raises "reject an empty ring buffer at create"
    (Invalid_argument "Vpin.create: n_buckets must be positive")
    (fun () -> ignore (Vpin.create ~config:{ Vpin.default_config with n_buckets = 0 } ()))

let test_update_never_raises_and_never_half_mutates () =
  (* `t` has no signature restriction, so a degenerate estimator can be built
     directly — the only way to reach the defensive paths now that `create`
     rejects the config. Two properties, both about the trading path: `update`
     must not raise, and a REFUSED update must leave every field as it found
     it. *)
  let degenerate : Vpin.t =
    { config = { Vpin.default_config with bucket_volume = 0 }
    ; buy_volume = 0.0
    ; sell_volume = 0.0
    ; buckets = Array.create ~len:Vpin.default_config.n_buckets 0.0
    ; bucket_idx = 0
    ; bucket_count = 0
    ; last_price = 4242
    ; classification = Vpin.Tick
    }
  in
  Vpin.update degenerate ~price_cents:9999 ~volume:250 ~side:(Some Buy);
  Alcotest.(check int) "baseline not advanced by a refused update" 4242 degenerate.last_price;
  close "no volume recorded" 0. (degenerate.buy_volume +. degenerate.sell_volume);
  Alcotest.(check int) "no bucket pushed" 0 degenerate.bucket_count;
  (* The other refusal: a non-positive volume must not move the baseline either. *)
  let t = Vpin.create () in
  Vpin.update t ~price_cents:500 ~volume:0 ~side:(Some Buy);
  Alcotest.(check int) "zero-volume tick does not move the baseline" 0 t.last_price

let test_overfull_bucket_does_not_fabricate_volume () =
  (* An estimator whose accumulators already exceed `bucket_volume` — which
     `create` plus `push_bucket` make unreachable today, but which a future
     checkpoint restore or a hand-built record could produce.

     The failure this pins is not a hang and not an exception. Measured with
     the `space <= 0` flush removed, these exact inputs give `space = -180`, so
     `chunk` is negative, `remaining` GROWS, and the loop spins until the
     accumulators fall back in range: THREE buckets pushed and vpin left at
     0.80, from fifty units of real volume. It terminates and it is silent —
     the toxicity gate just reads fabricated data.

     One 50-unit buy may push at most the one bucket it fills, and must leave
     exactly the 50 units it was given. *)
  let t = Vpin.create ~config:{ Vpin.default_config with bucket_volume = 100; n_buckets = 4 } () in
  t.buy_volume <- 250.0;   (* already past a full bucket *)
  t.sell_volume <- 30.0;
  Vpin.update t ~price_cents:100 ~volume:50 ~side:(Some Buy);
  Alcotest.(check int) "flushes the overfull bucket exactly once" 1 t.bucket_count;
  close "the update's own volume is all that remains" 50. (t.buy_volume +. t.sell_volume)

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
        ; "GPD shape/scale consistent under clamp",
          test_shape_and_scale_stay_consistent_when_the_clamp_bites
        ; "POT quantile survival", test_pot_quantile
        ; "AC nonnegative conservation", test_ac_nonnegative
        ; "BVC normal CDF", test_bvc_normal_cdf
        ; "volume bucket overflow", test_volume_bucket_overflow
        ; "volume batch invariance", test_bucket_batch_invariance
        ; "invalid bucket volume", test_invalid_bucket_volume
        ; "update never half-mutates", test_update_never_raises_and_never_half_mutates
        ; "overfull bucket does not fabricate", test_overfull_bucket_does_not_fabricate_volume
        ; "theta time direction", test_theta_time_direction ]
        ~f:(fun (name, f) -> Alcotest.test_case name `Quick f) ]
