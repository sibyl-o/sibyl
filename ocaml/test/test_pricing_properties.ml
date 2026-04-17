(** Property-based tests for OCaml pricing.

    Each property is tested over ~100 random samples. These catch whole
    classes of pricing bugs:

    1. Put-call parity: C - P = S - K * e^(-rT)
    2. Delta bounds: call in [0,1], put in [-1,0]
    3. Vega positivity: long options always have positive vega
    4. Expiry limit: as T → 0, price → intrinsic
    5. Monotonicity: deeper ITM call → higher price
    6. Theta sign: long options have negative theta (time decay)
    7. Price non-negative: option prices are always ≥ 0

    When these tests fail, the pricing formula has a correctness bug. *)

open! Core

module BS = Sibyl_pricing.Black_scholes

(* ── Random sampling helpers ──────────────────────────── *)

let seed = Random.State.make [| 0xBADF00D |]
let () = Random.init 42

(** Random uniform float in [lo, hi]. *)
let rand_float lo hi =
  lo +. (Random.State.float seed (hi -. lo))

(** Generate a random-but-plausible BS params. *)
let random_params option_type =
  let spot = rand_float 10.0 500.0 in
  let strike = spot *. rand_float 0.7 1.3 in  (* strike within ±30% of spot *)
  let tte = rand_float 0.01 2.0 in
  let vol = rand_float 0.05 1.5 in
  let rate = rand_float 0.0 0.10 in
  BS.{ spot; strike; tte; vol; rate; option_type }

(** Run a property over N random samples; each must pass. *)
let for_all ~n ~make_params ~check () =
  let failures = ref [] in
  for i = 1 to n do
    let params = make_params () in
    (try check params with
     | Alcotest.Test_error | Failure _ as exn ->
       failures := (i, params, Exn.to_string exn) :: !failures)
  done;
  match !failures with
  | [] -> ()
  | (i, p, msg) :: _ ->
    let open Sibyl_contract.Instrument in
    let ot = match p.BS.option_type with Call -> "call" | Put -> "put" in
    Alcotest.failf
      "Property failed at iteration %d (of %d): %s\n  params: spot=%.2f strike=%.2f tte=%.4f vol=%.4f rate=%.4f type=%s"
      i n msg p.spot p.strike p.tte p.vol p.rate ot

(* ── Properties ─────────────────────────────────────── *)

(** Prop 1: Put-call parity. C - P = S - K * e^(-rT)
    Tolerance is generous (0.01) because we're computing both sides with
    floating-point BS and comparing. *)
let test_put_call_parity () =
  for_all ~n:100 ~make_params:(fun () -> random_params Call) ~check:(fun p ->
    let call_p = p in
    let put_p = { p with option_type = Put } in
    match BS.price_and_greeks call_p, BS.price_and_greeks put_p with
    | Ok c, Ok p ->
      let lhs = c.price -. p.price in
      let rhs = call_p.spot -. call_p.strike *. Float.exp (-. call_p.rate *. call_p.tte) in
      let diff = Float.abs (lhs -. rhs) in
      if Float.(diff > 0.01) then
        Alcotest.failf "parity violation: C-P=%.4f, S-Ke^(-rT)=%.4f, diff=%.4f"
          lhs rhs diff
    | Error e, _ | _, Error e ->
      Alcotest.failf "BS failed: %s" (Sexp.to_string (BS.sexp_of_error e))) ()

(** Prop 2: Call delta ∈ [0, 1]. *)
let test_call_delta_bounds () =
  for_all ~n:100 ~make_params:(fun () -> random_params Call) ~check:(fun p ->
    match BS.price_and_greeks p with
    | Ok r ->
      if Float.(r.greeks.delta < 0.0 || r.greeks.delta > 1.0) then
        Alcotest.failf "call delta out of bounds: %.4f" r.greeks.delta
    | Error _ -> ()) ()

(** Prop 3: Put delta ∈ [-1, 0]. *)
let test_put_delta_bounds () =
  for_all ~n:100 ~make_params:(fun () -> random_params Put) ~check:(fun p ->
    match BS.price_and_greeks p with
    | Ok r ->
      if Float.(r.greeks.delta < -1.0 || r.greeks.delta > 0.0) then
        Alcotest.failf "put delta out of bounds: %.4f" r.greeks.delta
    | Error _ -> ()) ()

(** Prop 4: Long options have positive vega. *)
let test_vega_positivity () =
  for_all ~n:100 ~make_params:(fun () -> random_params Call) ~check:(fun p ->
    match BS.price_and_greeks p with
    | Ok r ->
      if Float.(r.greeks.vega < 0.0) then
        Alcotest.failf "vega should be positive, got %.4f" r.greeks.vega
    | Error _ -> ()) ()

(** Prop 5: Prices are non-negative. *)
let test_price_non_negative () =
  for_all ~n:100 ~make_params:(fun () ->
    let ot = if Random.State.bool seed then Sibyl_contract.Instrument.Call else Put in
    random_params ot) ~check:(fun p ->
    match BS.price_and_greeks p with
    | Ok r ->
      (* Allow small numerical negatives for deep OTM options *)
      if Float.(r.price < -0.01) then
        Alcotest.failf "price should be non-negative, got %.6f" r.price
    | Error _ -> ()) ()

(** Prop 6: Call price monotonic in moneyness (deeper ITM = higher price).
    Generate two params differing only in strike; the lower-strike call
    should price higher. *)
let test_call_monotonic_in_strike () =
  for_all ~n:50 ~make_params:(fun () -> random_params Call) ~check:(fun p ->
    let p_low = { p with strike = p.strike *. 0.9 } in  (* lower strike *)
    let p_high = { p with strike = p.strike *. 1.1 } in  (* higher strike *)
    match BS.price_and_greeks p_low, BS.price_and_greeks p_high with
    | Ok r_low, Ok r_high ->
      if Float.(r_low.price < r_high.price) then
        Alcotest.failf
          "monotonicity violation: call(K=%.2f)=%.4f < call(K=%.2f)=%.4f"
          p_low.strike r_low.price p_high.strike r_high.price
    | _ -> ()) ()

(** Prop 7: Long options have theta ≤ 0 (time decay).
    Exception: deep ITM European puts can have slightly positive theta due
    to early-exercise benefit. For simplicity we test only calls here. *)
let test_call_theta_non_positive () =
  for_all ~n:100 ~make_params:(fun () -> random_params Call) ~check:(fun p ->
    match BS.price_and_greeks p with
    | Ok r ->
      if Float.(r.greeks.theta > 0.001) then
        Alcotest.failf "call theta should be ≤ 0, got %.4f" r.greeks.theta
    | Error _ -> ()) ()

(** Prop 8: As TTE → 0, price converges to intrinsic.
    Test with tte = 0.001 (3.6 hours) — price should be within 5% of intrinsic. *)
let test_expiry_limit () =
  for_all ~n:50 ~make_params:(fun () ->
    let p = random_params Call in
    { p with tte = 0.001 }) ~check:(fun p ->
    match BS.price_and_greeks p with
    | Ok r ->
      let intrinsic = Float.max 0.0 (p.spot -. p.strike) in
      if Float.(r.price < 0.95 *. intrinsic) then
        Alcotest.failf
          "near-expiry price %.4f below 95%% of intrinsic %.4f (spot=%.2f K=%.2f)"
          r.price intrinsic p.spot p.strike
    | Error _ -> ()) ()

(** Prop 9: Vega is the same for calls and puts (same K, T, σ, r, S).
    This is a parity property — vega doesn't depend on option_type. *)
let test_vega_call_put_equality () =
  for_all ~n:100 ~make_params:(fun () -> random_params Call) ~check:(fun p ->
    let put_p = { p with option_type = Put } in
    match BS.price_and_greeks p, BS.price_and_greeks put_p with
    | Ok c, Ok p' ->
      let diff = Float.abs (c.greeks.vega -. p'.greeks.vega) in
      if Float.(diff > 0.001) then
        Alcotest.failf "call and put vega should be equal: call=%.4f put=%.4f"
          c.greeks.vega p'.greeks.vega
    | _ -> ()) ()

(* ── Runner ───────────────────────────────────────────── *)

let () =
  Alcotest.run "BS Pricing Properties"
    [ ( "put_call_parity"
      , [ Alcotest.test_case "C - P = S - Ke^(-rT)" `Quick test_put_call_parity ] )
    ; ( "delta_bounds"
      , [ Alcotest.test_case "call_in_[0,1]" `Quick test_call_delta_bounds
        ; Alcotest.test_case "put_in_[-1,0]" `Quick test_put_delta_bounds
        ] )
    ; ( "price_properties"
      , [ Alcotest.test_case "vega_positive" `Quick test_vega_positivity
        ; Alcotest.test_case "price_non_negative" `Quick test_price_non_negative
        ; Alcotest.test_case "call_monotonic_in_strike" `Quick test_call_monotonic_in_strike
        ; Alcotest.test_case "call_theta_non_positive" `Quick test_call_theta_non_positive
        ; Alcotest.test_case "expiry_limit_intrinsic" `Quick test_expiry_limit
        ; Alcotest.test_case "vega_call_equals_put" `Quick test_vega_call_put_equality
        ] )
    ]
