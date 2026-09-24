open! Core

module Svi = Sibyl_pricing.Vol_surface
module Local = Sibyl_pricing.Local_vol
module Live = Sibyl_trading.Live_surface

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

let test_zero_variance_is_valid () =
  (* "w < 0 -> None" versus "w <= 0 -> None": separated by a surface whose
     variance is exactly zero. The docstring promises [Some 0.0]. *)
  let flat_zero : Svi.params = { a = 0.0; b = 0.0; rho = 0.0; m = 0.0; sigma = 0.1 } in
  match Svi.interpolate_vol flat_zero ~log_moneyness:0.0 ~tte:0.5 with
  | Some iv -> Alcotest.(check (float 0.0)) "zero variance is a valid zero IV" 0.0 iv
  | None -> Alcotest.fail "zero variance was rejected"

let test_overflowed_iv_is_absent () =
  (* w(0) = 0.06 on [wing]; over a subnormal tte, w / tte = 6e308 overflows
     to +inf and sqrt keeps it there. Round-1 panel (2026-09-23): deleting
     the final [is_finite iv] survived every test. The 1e-300 control is the
     same surface at a representable ratio, so the None is the overflow's. *)
  Alcotest.(check bool) "an overflowed IV is absent, never +inf" true
    (Option.is_none (Svi.interpolate_vol wing ~log_moneyness:0.0 ~tte:1e-310));
  Alcotest.(check bool) "control: the same surface at tte = 1e-300 is an IV" true
    (Option.is_some (Svi.interpolate_vol wing ~log_moneyness:0.0 ~tte:1e-300))

let test_underflowed_variance_is_not_an_observation () =
  (* iv > 0 and tte > 0 do not imply w > 0: 1e-200^2 underflows to 0.0. Such a
     row used to be valid, and a chain of them reached fit_candidate's
     mean_w = 0 — "unreachable" per its comment — scoring 0/0 and being
     refused only because NaN fails the bar. It must fail the validity filter
     instead, so fit_candidate never produces a score (the old code returned
     Some (p, nan) here, which is what the second check tells apart). *)
  let row iv : Svi.vol_point = { strike = 100.0; tte_years = 1.0; iv; log_moneyness = 0.0 } in
  Alcotest.(check bool) "w underflowed to 0.0: not an observation" false
    (Svi.is_valid_point (row 1e-200));
  Alcotest.(check bool) "control: w = 1e-200 is tiny but positive" true
    (Svi.is_valid_point (row 1e-100));
  (* The other side of the same conjunct (round-2 panel, GLM): iv = 1e200 is
     finite and positive, but w = 1e400 overflows to +inf, which passes
     [w > 0.0]. Only [is_finite w] refuses it, and nothing tested it. *)
  Alcotest.(check bool) "w overflowed to +inf: not an observation" false
    (Svi.is_valid_point (row 1e200));
  let chain = List.init 6 ~f:(fun i -> { (row 1e-200) with strike = 90.0 +. Float.of_int (4 * i) }) in
  Alcotest.(check bool) "an all-underflow chain has no candidate to score" true
    (Option.is_none (Svi.fit_candidate chain ~spot:100.0))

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
  (* Every observation invalid: nothing survives the filter, so no fit. *)
  List.iter [ Float.nan; -0.5 ] ~f:(fun tte_years ->
    let points = List.map (conflicting_points 1.0) ~f:(fun p ->
      { p with tte_years; iv = 0.25 }) in
    Alcotest.(check bool) "all-invalid observations rejected" true
      (Option.is_none (Svi.fit points ~spot:100.0)))

(* ── The 15% bar, pinned from both sides ─────────────────────────────── *)

(** Quotes in PAIRS at each strike, w_k(1 + r) and w_k(1 - r). For any
    curve the least-squares optimum through a pair is its midpoint, with
    residual 2 r² w_k². The midpoints lie on an SVI curve, so the global
    optimum is attainable and exactly computable:
      RMSE = r · rms(w_k),   mean_w = mean(w_k),
      RMSE / mean_w = r · rms(w_k) / mean(w_k).
    [relative_rmse] is that ratio; r is solved from it. *)
let paired_chain ~relative_rmse =
  let known : Svi.params = { a = 0.04; b = 0.1; rho = -0.3; m = 0.0; sigma = 0.1 } in
  let spot = 100.0 and tte = 0.5 in
  let strikes = [ 85.0; 95.0; 105.0; 115.0 ] in
  let ws = List.map strikes ~f:(fun s -> Svi.total_variance known (Float.log (s /. spot))) in
  let n = Float.of_int (List.length ws) in
  let mean_w = List.sum (module Float) ws ~f:Fn.id /. n in
  let rms_w = Float.sqrt (List.sum (module Float) ws ~f:(fun w -> w *. w) /. n) in
  let r = relative_rmse *. mean_w /. rms_w in
  List.concat_map (List.zip_exn strikes ws) ~f:(fun (strike, w) ->
    List.map [ 1.0 +. r; 1.0 -. r ] ~f:(fun scale ->
      Svi.{ strike; tte_years = tte; iv = Float.sqrt (w *. scale /. tte)
          ; log_moneyness = Float.log (strike /. spot) }))

let test_fit_bar_is_pinned_from_both_sides () =
  (* Two readings: "the bar is 15%" and "the bar is anything in
     (0.05, 0.92)". The inputs that separate them: a chain whose best
     attainable relative RMSE is 14% (must fit) and one whose best is
     16% (cannot fit, whatever the optimizer does). *)
  let scored relative_rmse =
    match Svi.fit_candidate (paired_chain ~relative_rmse) ~spot:100.0 with
    | None -> Alcotest.fail "paired chain has 8 valid points"
    | Some (_, achieved) ->
      (* The optimizer cannot beat the analytic optimum. *)
      Alcotest.(check bool) "achieved >= attainable minimum" true
        Float.(achieved >= relative_rmse -. 1e-9);
      achieved
  in
  let under = scored 0.14 in
  Alcotest.(check bool) (sprintf "achieved %.4f below the bar" under) true
    Float.(under < Svi.max_relative_rmse);
  Alcotest.(check bool) "best attainable 14% relative RMSE is accepted" true
    (Option.is_some (Svi.fit (paired_chain ~relative_rmse:0.14) ~spot:100.0));
  ignore (scored 0.16 : float);
  Alcotest.(check bool) "best attainable 16% relative RMSE is rejected" true
    (Option.is_none (Svi.fit (paired_chain ~relative_rmse:0.16) ~spot:100.0))

(* ── Invalid rows are dropped, not fatal ─────────────────────────────── *)

let smooth_chain n =
  let known : Svi.params = { a = 0.04; b = 0.1; rho = -0.3; m = 0.0; sigma = 0.1 } in
  let spot = 100.0 and tte = 0.5 in
  List.take [ 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0 ] n
  |> List.map ~f:(fun strike ->
       let k = Float.log (strike /. spot) in
       Svi.{ strike; tte_years = tte
           ; iv = Float.sqrt (Svi.total_variance known k /. tte)
           ; log_moneyness = k })

(* One row per conjunct of [is_valid_point], because the first version covered
   three of its seven. Dropping `Float.is_finite p.log_moneyness` or
   `Float.(p.strike > 0.0)` left the whole suite green — the NaN-strike row fails
   on `is_finite p.strike` FIRST and so never exercises the log-moneyness term.
   Each row below isolates ONE conjunct, every other field valid. *)
let junk_rows : Svi.vol_point list =
  [ { strike = 100.0; tte_years = 0.5; iv = 0.0; log_moneyness = 0.0 }            (* vendor IV placeholder *)
  ; { strike = Float.nan; tte_years = 0.5; iv = 0.25; log_moneyness = Float.nan } (* junk strike *)
    (* Strike alone, every other field valid. The row above has TWO invalid
       fields, so it fails on log-moneyness even with `is_finite strike`
       deleted, so it does not isolate the strike conjunct on its own.
       And an INFINITE strike, which `strike > 0.0` accepts (`infinity > 0.0`
       is true), so only finiteness refuses it. *)
  ; { strike = Float.nan; tte_years = 0.5; iv = 0.25; log_moneyness = 0.0 }
  ; { strike = Float.infinity; tte_years = 0.5; iv = 0.25; log_moneyness = 0.0 }
    (* And the MIRROR of that isolation, which the strike fix left open: a valid
       strike with a non-finite log-moneyness. The original junk row had BOTH
       fields bad, so `&& Float.is_finite p.log_moneyness` in the admission
       predicate could be deleted and row 2 was still excluded by the strike
       check. The strike half was fixed first and left this one open. *)
  ; { strike = 100.0; tte_years = 0.5; iv = 0.25; log_moneyness = Float.nan }
  ; { strike = 100.0; tte_years = 0.5; iv = 0.25; log_moneyness = Float.infinity }
  ; { strike = 100.0; tte_years = Float.nan; iv = 0.25; log_moneyness = 0.0 }     (* junk expiry *)
  ; { strike = -100.0; tte_years = 0.5; iv = 0.25; log_moneyness = 0.0 }          (* negative strike *)
  ; { strike = 0.0; tte_years = 0.5; iv = 0.25; log_moneyness = 0.0 }             (* zero strike *)
  ; { strike = 100.0; tte_years = -0.5; iv = 0.25; log_moneyness = 0.0 }          (* expiry in the past *)
  ; { strike = 100.0; tte_years = 0.0; iv = 0.25; log_moneyness = 0.0 }           (* expiry now *)
  ; { strike = 100.0; tte_years = 0.5; iv = Float.nan; log_moneyness = 0.0 }      (* NaN IV *)
  ; { strike = 100.0; tte_years = 0.5; iv = -0.25; log_moneyness = 0.0 }          (* negative IV *)
  ; { strike = 100.0; tte_years = 0.5; iv = 0.25; log_moneyness = Float.nan }     (* NaN log-moneyness ONLY *)
  ; { strike = 100.0; tte_years = 0.5; iv = 0.25; log_moneyness = Float.infinity } (* infinite log-moneyness *)
    (* Total variance overflows while every field is individually finite and
       positive — the conjunct that exists for exactly this shape. *)
  ; { strike = 100.0; tte_years = 1e200; iv = 1e200; log_moneyness = 0.0 }
  ]

let test_the_gate_fails_closed_on_a_non_finite_candidate () =
  (* The optimizer cannot be made to diverge on demand, so the gate's predicate
     is tested directly — which is why `accepts_candidate` was split out of
     `fit`. Every comparison in it is FALSE on NaN (`nan <= 0.0`,
     `abs nan >= 1.0` and `nan > 0.15` all evaluate false), so without an
     explicit finiteness check a NaN fit is ACCEPTED and the gate fails OPEN on
     precisely the input a diverged Nelder-Mead produces. Measured before this
     existed: deleting `not (Float.is_finite relative_rmse)` from `fit` left all
     thirteen tests green. *)
  let ok : Svi.params = { a = 0.04; b = 0.1; rho = -0.3; m = 0.0; sigma = 0.1 } in
  Alcotest.(check bool) "a clean candidate is accepted" true
    (Svi.accepts_candidate ok ~relative_rmse:0.05);
  Alcotest.(check bool) "a NaN score is refused" false
    (Svi.accepts_candidate ok ~relative_rmse:Float.nan);
  Alcotest.(check bool) "an infinite score is refused" false
    (Svi.accepts_candidate ok ~relative_rmse:Float.infinity);
  (* A NEGATIVE score. `-inf <= max_relative_rmse` is TRUE, so before the
     `relative_rmse >= 0.0` conjunct below existed, `Float.is_finite` was the
     only thing refusing this row — the opposite of the "belt-and-braces" the
     comment used to claim. Both now refuse it, which is why deleting the
     `is_finite` call survives this test today; see the two-sided walk in
     `accepts_candidate`'s docstring. *)
  Alcotest.(check bool) "a negative-infinite score is refused" false
    (Svi.accepts_candidate ok ~relative_rmse:Float.neg_infinity);
  (* THE THRESHOLD CONJUNCT ITSELF, which nothing pinned. Every non-finite row
     above is caught by an `is_finite` call, so deleting
     `relative_rmse <= max_relative_rmse` left this test green. These two rows
     pin both the conjunct and its INCLUSIVE direction: weakening `<=` to `<`
     fails the first of them. *)
  Alcotest.(check bool) "a score exactly at the bar is accepted" true
    (Svi.accepts_candidate ok ~relative_rmse:Svi.max_relative_rmse);
  Alcotest.(check bool) "a score a hair over the bar is refused" false
    (Svi.accepts_candidate ok ~relative_rmse:(Svi.max_relative_rmse +. 1e-9));
  (* On that epsilon: the binary64 spacing at 0.15 is 2.776e-17, so 1e-9 is
     ~3.6e7 representable doubles and `0.15 +. 1e-9` is emphatically not
     `0.15`. Measured, because a reviewer called the row a no-op on the grounds
     that it rounds back — reaching for 5.96e-9, which is neither the spacing
     nor a binary64 quantity: it is how far the nearest FLOAT32 to 0.15 sits
     from 0.15. (The float32 spacing there is 2^-26 = 1.49e-8.) *)
  (* A FINITE NEGATIVE score, which is the gap the -inf row above does NOT
     cover: `is_finite (-1.0)` is true and `-1.0 <= 0.15` is true, so an
     earlier revision refused -inf and ACCEPTED -1.0 — and defended that by
     assigning "an RMSE is non-negative" to fit_candidate, which is the same
     argument this gate rejects for `a` and `m`. Now bounded below, with 0.0
     pinning the inclusive edge: weakening `>= 0.0` to `> 0.0` fails it. *)
  Alcotest.(check bool) "a finite negative score is refused" false
    (Svi.accepts_candidate ok ~relative_rmse:(-1.0));
  Alcotest.(check bool) "a zero score is accepted" true
    (Svi.accepts_candidate ok ~relative_rmse:0.0);
  (* THE SHAPE BOUNDS, for FINITE violations — which nothing pinned. Every `b`
     and `sigma` row below is non-finite, so `b > 0.0` and `sigma > 0.0` could
     be deleted, or weakened to `>= 0.0`, and this test stayed green. The
     consequence is the failure mode the whole PR is about:
     with b < 0 or sigma < 0 the total variance goes negative for some k, and
     the IV conversion `sqrt w` yields NaN at those points — reached with
     perfectly finite inputs. *)
  List.iter
    [ ({ ok with b = 0.0 }, "b = 0")
    ; ({ ok with b = -1.0 }, "b < 0")
    ; ({ ok with sigma = 0.0 }, "sigma = 0")
    ; ({ ok with sigma = -1.0 }, "sigma < 0")
    ]
    ~f:(fun ((bad : Svi.params), label) ->
      Alcotest.(check bool)
        (Printf.sprintf "a finite out-of-shape %s is refused" label)
        false
        (Svi.accepts_candidate bad ~relative_rmse:0.05));
  List.iter
    [ ({ ok with b = Float.nan }, "b")
    ; ({ ok with rho = Float.nan }, "rho")
    ; ({ ok with sigma = Float.nan }, "sigma")
    ; ({ ok with b = Float.infinity }, "infinite b")
      (* sigma's infinity twin: `infinity > 0.0` is true, so `is_finite p.sigma`
         is load-bearing exactly as `is_finite p.b` is. An earlier revision
         pinned only the b half. *)
    ; ({ ok with sigma = Float.infinity }, "infinite sigma")
      (* `a` and `m` were unconstrained entirely: a NaN in either passed the
         gate and makes the surface NaN at every point. *)
    ; ({ ok with a = Float.nan }, "a")
    ; ({ ok with m = Float.nan }, "m")
    ; ({ ok with a = Float.infinity }, "infinite a")
      (* m's infinity twin, and the negative infinities for both. With only the
         NaN row, `is_finite p.m` -> `not (Float.is_nan p.m)` survived: nothing
         else in the gate mentions `m`, so a NaN row pins the conjunct's
         EXISTENCE but not that it refuses infinities — the
         same asymmetry the sigma twin above fixed, recreated one row short. *)
    ; ({ ok with m = Float.infinity }, "infinite m")
    ; ({ ok with a = Float.neg_infinity }, "negative-infinite a")
    ; ({ ok with m = Float.neg_infinity }, "negative-infinite m")
    ]
    ~f:(fun ((bad : Svi.params), label) ->
      Alcotest.(check bool)
        (Printf.sprintf "a non-finite %s is refused" label)
        false
        (Svi.accepts_candidate bad ~relative_rmse:0.05));
  (* The |rho| = 1 boundary, which `< 1.0` rejects and `<= 1.0` would not.
     Both signs, because the NEGATIVE one is the only row that kills dropping
     the `Float.abs`: `-1.0 < 1.0` is true, so the mutant accepts it. *)
  List.iter [ 1.0; -1.0 ] ~f:(fun rho ->
    Alcotest.(check bool)
      (Printf.sprintf "rho = %.1f is degenerate and refused" rho)
      false
      (Svi.accepts_candidate { ok with rho } ~relative_rmse:0.05))

let test_one_junk_row_does_not_veto_the_surface () =
  (* Three readings: the junk row vetoes the fit (all-or-nothing); the
     junk row is fitted as a real quote; the junk row is dropped. The
     input that separates them: a clean chain with and without one junk
     row — the surface AND its diagnostics must be identical. *)
  let clean = smooth_chain 9 in
  let reference = Option.value_exn (Svi.fit_with_diagnostics clean ~spot:100.0) in
  List.iter junk_rows ~f:(fun junk ->
    match Svi.fit_with_diagnostics (clean @ [ junk ]) ~spot:100.0 with
    | None -> Alcotest.fail "one junk row refused the whole surface"
    | Some (p, diag) ->
      Alcotest.(check bool) "junk row was dropped, not fitted" true
        (Svi.compare_params p (fst reference) = 0);
      Alcotest.(check (float 0.0)) "diagnostics ignore the junk row"
        (snd reference).mse diag.mse);
  (* The floor counts VALID rows: six are enough, five are not. *)
  let junk = List.hd_exn junk_rows in
  Alcotest.(check bool) "six valid rows plus one junk row fit" true
    (Option.is_some (Svi.fit (smooth_chain 6 @ [ junk ]) ~spot:100.0));
  Alcotest.(check bool) "five valid rows plus one junk row do not fit" true
    (Option.is_none (Svi.fit (smooth_chain 5 @ [ junk ]) ~spot:100.0))

(* ── Mispricing scores: units AND direction, one and two expiries ────── *)

let today () = Date.today ~zone:Time_float.Zone.utc

let contract ~occ_symbol ~strike ~expiry ~iv : Sibyl_ipc.Message.options_chain_contract =
  { occ_symbol; underlying = "AUDIT"; strike; expiry; contract_type = "call"
  ; bid = 1.0; ask = 1.1; last = 1.05; volume = 100; oi = 100
  ; iv; delta = 0.5; gamma = 0.01; theta = -0.01; vega = 0.1 }

(** Seven strikes, one 30-day expiry, IVs scattered around 0.255. *)
let single_expiry_surface ?(extra = fun ~expiry:_ -> []) () =
  let expiry = Date.to_string (Date.add_days (today ()) 30) in
  let ivs = [| 0.25; 0.27; 0.24; 0.26; 0.25; 0.28; 0.24 |] in
  let contracts = List.init 7 ~f:(fun i ->
    contract ~occ_symbol:(sprintf "AUDIT%d" i)
      ~strike:(85.0 +. Float.of_int (i * 5)) ~expiry ~iv:ivs.(i)) in
  Live.calibrate_underlying ~underlying:"AUDIT" ~spot:100.0
    ~contracts:(contracts @ extra ~expiry)

(** Two expiries (30d, 90d) on ONE SVI total-variance curve, so the pooled
    single-slice fit is consistent, with per-contract noise so every
    residual is nonzero. tte now VARIES across scored contracts: a z-score
    built with a constant 30-day tte, or with one maturity for the
    residual and another for the fit, can no longer hide behind a fixture
    where tte is the same number everywhere. *)
let two_expiry_surface () =
  let known : Svi.params = { a = 0.006; b = 0.04; rho = -0.3; m = 0.0; sigma = 0.1 } in
  let spot = 100.0 in
  let noise = [| 1.03; 0.97; 1.02; 0.98; 1.04; 0.96; 1.01 |] in
  let contracts = List.concat_map [ 30; 90 ] ~f:(fun days ->
    let expiry = Date.to_string (Date.add_days (today ()) days) in
    let tte = Float.of_int days /. 365.0 in
    List.init 7 ~f:(fun i ->
      let strike = 85.0 +. Float.of_int (i * 5) in
      let w = Svi.total_variance known (Float.log (strike /. spot)) in
      let iv = Float.sqrt (w /. tte) *. noise.((i + (days / 30)) mod 7) in
      contract ~occ_symbol:(sprintf "AUDIT%dD%d" days i) ~strike ~expiry ~iv)) in
  Live.calibrate_underlying ~underlying:"AUDIT" ~spot ~contracts

let check_mean_square_one (surface : Live.underlying_surface) ~n =
  Alcotest.(check int) "all observations scored" n (List.length surface.contracts);
  Alcotest.(check bool) "nonzero residual fixture" true Float.(surface.fit_mse > 1e-12);
  let mean_square = List.fold surface.contracts ~init:0.0 ~f:(fun total c ->
      total +. c.zscore *. c.zscore) /. Float.of_int n in
  (* Residuals divided by their own RMSE must have mean square one.
     This identity fails when IV differences are divided by variance RMSE. *)
  Alcotest.(check (float 1e-8)) "dimensionless residual normalization" 1.0 mean_square

(** Direction. mean(z²) = 1 is invariant under z -> -z, so it cannot tell
    "positive = rich" from "positive = cheap". The input that separates
    them is any contract whose market IV differs from its fitted IV: its
    z must carry the sign of (market_iv - fitted_iv). *)
let check_scores_are_directional (surface : Live.underlying_surface) =
  List.iter surface.contracts ~f:(fun c ->
    Alcotest.(check bool)
      (sprintf "%s: sign(zscore) = sign(market_iv - fitted_iv)" c.occ_symbol) true
      Float.(c.zscore *. (c.market_iv -. c.fitted_iv) > 0.0));
  let rich = List.count surface.contracts ~f:(fun c -> Float.(c.zscore > 0.0)) in
  let cheap = List.count surface.contracts ~f:(fun c -> Float.(c.zscore < 0.0)) in
  Alcotest.(check bool) "fixture has both rich and cheap contracts" true
    (rich > 0 && cheap > 0)

let test_mispricing_scores_use_variance_units () =
  check_mean_square_one (single_expiry_surface ()) ~n:7

let test_mispricing_sign_is_direction () =
  let surface = single_expiry_surface () in
  check_scores_are_directional surface;
  let find sym = List.find_exn surface.contracts ~f:(fun c -> String.equal c.occ_symbol sym) in
  (* AUDIT5 (110) quotes 0.28 between 0.25 and 0.24: above any smooth fit.
     AUDIT2 (95) quotes 0.24 between 0.27 and 0.26: below it. *)
  Alcotest.(check bool) "highest-IV contract is rich (z > 0)" true
    Float.((find "AUDIT5").zscore > 0.0);
  Alcotest.(check bool) "lowest-IV contract is cheap (z < 0)" true
    Float.((find "AUDIT2").zscore < 0.0)

let test_mispricing_scores_across_expiries () =
  let surface = two_expiry_surface () in
  let expiries =
    List.map surface.contracts ~f:(fun c -> c.expiry)
    |> List.dedup_and_sort ~compare:String.compare
  in
  Alcotest.(check int) "two maturities scored" 2 (List.length expiries);
  check_mean_square_one surface ~n:14;
  check_scores_are_directional surface

let test_an_unquoted_contract_is_neither_fitted_nor_scored () =
  (* [Live.usable_contracts] drops bid <= 0 ONCE, for the fit and the scores
     alike (each used to re-check it). Round-2 sweep, 2026-09-23: deleting that
     filter survived the whole OCaml suite, so a published IV on a no-bid
     contract would have been fitted and scored. The bid = 1.0 control is the
     same contract, so the bid = 0.0 absence is the filter's doing. *)
  let extra ~bid ~expiry =
    [ { (contract ~occ_symbol:"EXTRA" ~strike:102.5 ~expiry ~iv:0.255) with bid } ]
  in
  let has_extra (s : Live.underlying_surface) =
    List.exists s.contracts ~f:(fun c -> String.equal c.occ_symbol "EXTRA")
  in
  let quoted = single_expiry_surface ~extra:(extra ~bid:1.0) () in
  Alcotest.(check bool) "control: a quoted contract is scored" true (has_extra quoted);
  Alcotest.(check int) "control: and fitted" 8 quoted.n_points;
  let unquoted = single_expiry_surface ~extra:(extra ~bid:0.0) () in
  Alcotest.(check bool) "an unquoted contract is not scored" false (has_extra unquoted);
  Alcotest.(check int) "nor fitted" 7 unquoted.n_points

let test_published_iv_does_not_resurrect_expired_contract () =
  let yesterday = Date.to_string (Date.add_days (today ()) (-1)) in
  List.iter [ yesterday; "not-a-date" ] ~f:(fun expiry ->
    let c = contract ~occ_symbol:"EXPIRED" ~strike:100.0 ~expiry ~iv:0.25 in
    Alcotest.(check bool) "published IV still needs positive known maturity" true
      (Option.is_none (Live.effective_iv ~spot:100.0 ~rate:0.05 c)))

let test_a_carried_tenor_is_validated_where_it_is_used () =
  (* [effective_iv_at] takes the tenor instead of reading the clock, so the
     refusal that used to come from [tte_years_of_expiry] must now be its own.
     A sane published IV is the case that would otherwise return [Some] with
     no maturity check at all. The positive tenor is the control. *)
  let expiry = Date.to_string (Date.add_days (today ()) 30) in
  let c = contract ~occ_symbol:"CARRIED" ~strike:100.0 ~expiry ~iv:0.25 in
  List.iter [ 0.0; -0.1; Float.nan; Float.infinity ] ~f:(fun tte ->
    Alcotest.(check bool)
      (Printf.sprintf "tte = %g is refused even with a published IV" tte)
      true
      (Option.is_none (Live.effective_iv_at ~spot:100.0 ~rate:0.05 ~tte c)));
  Alcotest.(check (option (float 0.0))) "control: a positive tenor returns the published IV"
    (Some 0.25) (Live.effective_iv_at ~spot:100.0 ~rate:0.05 ~tte:0.1 c);
  (* Round-3 named survivors (2026-09-24). The guard is "> 0", not "above some
     floor": a tenor of 1e-9 is tiny but valid, so moving the bound up
     ([tte <= 0.001]) must fail here. 1e-9 alone did not pin "> 0" itself — a
     floor of 1e-10 still accepted it (round 2 on #2324, OpenAI; run, it
     survived) — so the smallest positive float is checked too: no positive
     floor admits it. And the SPOT half of the same guard was never exercised —
     every case held spot at 100.0 — so deleting [is_finite spot] or
     [spot <= 0.0] survived. *)
  Alcotest.(check (option (float 0.0))) "a tiny positive tenor is still a tenor"
    (Some 0.25) (Live.effective_iv_at ~spot:100.0 ~rate:0.05 ~tte:1e-9 c);
  Alcotest.(check (option (float 0.0))) "the smallest positive tenor is still a tenor"
    (Some 0.25)
    (Live.effective_iv_at ~spot:100.0 ~rate:0.05 ~tte:Float.min_positive_subnormal_value c);
  List.iter [ Float.nan; Float.infinity; 0.0; -1.0 ] ~f:(fun spot ->
    Alcotest.(check bool)
      (Printf.sprintf "spot = %g is refused even with a published IV" spot)
      true
      (Option.is_none (Live.effective_iv_at ~spot ~rate:0.05 ~tte:0.1 c)));
  (* The spot half's own "> 0" boundary, pinned the way the tenor's is: every
     accepted spot above was 100.0, so [spot <= 1.0] survived (round 3 on
     #2324, GLM and Kimi; run, it survived). *)
  Alcotest.(check (option (float 0.0))) "the smallest positive spot is still a spot"
    (Some 0.25)
    (Live.effective_iv_at ~spot:Float.min_positive_subnormal_value ~rate:0.05 ~tte:0.1 c)

let test_usable_contracts_carry_the_tenor_they_read () =
  (* [usable_contracts] returns (contract, iv, tte) and the fit and the scores
     both use that tte. Round 3 (GLM) named substituting 30/365 in the tuple as a
     survivor; run on 2026-09-24 it DIES, on "mispricing scores across expiries",
     whose fixture spans expiries. This pins the tenor directly on one contract so
     the property does not rest on a scores fixture. Ten days out is 10/365, and
     deliberately NOT 30/365 — the constant the old fallback invented.

     The library reads the clock itself, so a run straddling UTC midnight sees 9
     days where this test computed 10. Read the date on both sides: if it moved,
     both tenors are right answers. *)
  let before = today () in
  let expiry = Date.to_string (Date.add_days before 10) in
  let c = contract ~occ_symbol:"TENDAY" ~strike:100.0 ~expiry ~iv:0.25 in
  let result = Live.usable_contracts ~spot:100.0 ~rate:0.05 [ c ] in
  let after = today () in
  match result with
  | [ (_, iv, tte) ] ->
    Alcotest.(check (float 0.0)) "the published IV is carried" 0.25 iv;
    if Date.equal before after
    then Alcotest.(check (float 1e-15)) "the tenor is days / 365 as read" (10.0 /. 365.0) tte
    else
      Alcotest.(check bool) "across midnight: 10 or 9 days" true
        Float.(abs (tte - (10.0 /. 365.0)) < 1e-15 || abs (tte - (9.0 /. 365.0)) < 1e-15)
  | other -> Alcotest.failf "expected exactly one usable contract, got %d" (List.length other)

(* [f] evaluated inside one UTC date. The library reads the clock itself, so a
   call straddling midnight answers about a different day than the test asked
   about; skipping the assertion then would let the mutant it targets live for
   that run (round 2 on #2324, OpenAI, DeepSeek). Retry instead — midnight can
   fall inside at most one attempt. *)
let within_one_utc_date f =
  let rec attempt n =
    let d = today () in
    let r = f d in
    if Date.equal d (today ())
    then r
    else if n > 0
    then attempt (n - 1)
    else Alcotest.fail "the UTC date changed during three consecutive attempts"
  in
  attempt 2

let test_an_expiry_today_has_no_tenor () =
  (* [days <= 0], not [days < 0]: a contract expiring today has no time left to
     price. Through [usable_contracts] a [Some 0.0] would be refused again by
     [effective_iv_at]'s own [tte <= 0.0], which masks this boundary, so it is
     checked where it is decided (round 1 on #2324, GLM and Mistral). *)
  Alcotest.(check (option (float 0.0))) "expiring today: no tenor" None
    (within_one_utc_date (fun d -> Live.tte_years_of_expiry (Date.to_string d)));
  Alcotest.(check (option (float 1e-15))) "control: tomorrow is one day"
    (Some (1.0 /. 365.0))
    (within_one_utc_date (fun d ->
       Live.tte_years_of_expiry (Date.to_string (Date.add_days d 1))))

let () =
  Alcotest.run "surface math audit"
    [ "regressions",
      [ Alcotest.test_case "Dupire wing density" `Quick test_dupire_wing
      ; Alcotest.test_case "negative butterfly density" `Quick test_negative_density_rejected
      ; Alcotest.test_case "invalid SVI variance" `Quick test_invalid_interpolated_variance
      ; Alcotest.test_case "zero SVI variance is valid" `Quick test_zero_variance_is_valid
      ; Alcotest.test_case "overflowed IV is absent" `Quick test_overflowed_iv_is_absent
      ; Alcotest.test_case "underflowed variance is not an observation" `Quick
          test_underflowed_variance_is_not_an_observation
      ; Alcotest.test_case "invalid local variance" `Quick test_invalid_local_variance
      ; Alcotest.test_case "relative fit error" `Quick test_fit_error_is_relative_rmse
      ; Alcotest.test_case "invalid fit observations" `Quick test_invalid_fit_inputs
      ; Alcotest.test_case "fit bar pinned from both sides" `Quick test_fit_bar_is_pinned_from_both_sides
      ; Alcotest.test_case "one junk row does not veto" `Quick test_one_junk_row_does_not_veto_the_surface
      ; Alcotest.test_case "gate fails closed on non-finite" `Quick
          test_the_gate_fails_closed_on_a_non_finite_candidate
      ; Alcotest.test_case "mispricing score units" `Quick test_mispricing_scores_use_variance_units
      ; Alcotest.test_case "mispricing score direction" `Quick test_mispricing_sign_is_direction
      ; Alcotest.test_case "mispricing scores across expiries" `Quick test_mispricing_scores_across_expiries
      ; Alcotest.test_case "unquoted contract neither fitted nor scored" `Quick
          test_an_unquoted_contract_is_neither_fitted_nor_scored
      ; Alcotest.test_case "expired published IV" `Quick test_published_iv_does_not_resurrect_expired_contract
      ; Alcotest.test_case "carried tenor validated where used" `Quick
          test_a_carried_tenor_is_validated_where_it_is_used
      ; Alcotest.test_case "usable contracts carry the tenor they read" `Quick
          test_usable_contracts_carry_the_tenor_they_read
      ; Alcotest.test_case "an expiry today has no tenor" `Quick test_an_expiry_today_has_no_tenor
      ] ]
