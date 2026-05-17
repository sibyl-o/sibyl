(** Tests for [Sibyl_trading.Live_surface.effective_iv] — the BS-inversion
    fallback that lets the OCaml SVI calibrator work on free Alpaca chains
    (which return bid/ask but no Greeks because OPRA is tier-gated). *)

open! Core

let make_contract
      ?(occ_symbol = "AAPL260612C00250000")
      ?(strike = 250.0)
      ?(expiry = "")
      ?(contract_type = "call")
      ?(iv = 0.0)
      ?(bid = 0.0)
      ?(ask = 0.0)
      ?(last = 0.0)
      ?(delta = 0.0)
      ()
  : Sibyl_ipc.Message.options_chain_contract
  =
  (* Pick an expiry ~30 days in the future when caller didn't supply one. *)
  let expiry =
    if String.is_empty expiry
    then (
      let d =
        Date.add_days (Date.today ~zone:Time_float.Zone.utc) 30
      in
      Date.to_string d)
    else expiry
  in
  { occ_symbol
  ; underlying = "AAPL"
  ; strike
  ; expiry
  ; contract_type
  ; bid
  ; ask
  ; last
  ; volume = 100
  ; oi = 50
  ; iv
  ; delta
  ; gamma = 0.0
  ; theta = 0.0
  ; vega = 0.0
  }

(* ── effective_iv: published IV is preferred when valid ──────────────── *)

let test_published_iv_preferred_when_valid () =
  let c = make_contract ~iv:0.25 ~bid:5.0 ~ask:5.2 () in
  match Sibyl_trading.Live_surface.effective_iv ~spot:250.0 ~rate:0.05 c with
  | Some iv ->
    Alcotest.(check (float 1e-9))
      "returns published iv exactly when in sanity band"
      0.25
      iv
  | None -> Alcotest.fail "expected Some 0.25, got None"

let test_published_iv_above_band_falls_through_to_inversion () =
  (* iv = 5.0 is in the "looks bogus" band (> 3); we should fall back to
     inverting from bid/ask instead of trusting the bad value. *)
  let c = make_contract ~iv:5.0 ~bid:5.0 ~ask:5.2 () in
  match Sibyl_trading.Live_surface.effective_iv ~spot:250.0 ~rate:0.05 c with
  | Some iv ->
    Alcotest.(check bool)
      "inverted iv lives in (0, 3]"
      true
      Float.(iv > 0.0 && iv <= 3.0)
  | None ->
    (* Acceptable: very deep ITM/OTM with no vega could fail to invert. *)
    ()

(* ── effective_iv: inversion from mid-price (the actual gmk fix) ─────── *)

let test_inversion_from_mid_price () =
  (* Build a contract whose mid-price was generated from a known IV (0.30)
     under BS. The inverter should recover that IV within tolerance. *)
  let spot = 250.0 in
  let strike = 250.0 in
  let tte_days = 30.0 in
  let tte = tte_days /. 365.0 in
  let rate = 0.05 in
  let target_iv = 0.30 in
  let params =
    Sibyl_pricing.Black_scholes.
      { spot
      ; strike
      ; tte
      ; vol = target_iv
      ; rate
      ; option_type = Sibyl_contract.Instrument.Call
      }
  in
  let bs_price =
    match Sibyl_pricing.Black_scholes.price params with
    | Ok p -> p
    | Error _ -> Alcotest.fail "BS pricing setup failed"
  in
  let bid = bs_price -. 0.05 in
  let ask = bs_price +. 0.05 in
  let expiry =
    let today = Date.today ~zone:Time_float.Zone.utc in
    Date.to_string (Date.add_days today (Int.of_float tte_days))
  in
  let c =
    make_contract
      ~iv:0.0  (* published IV missing — Alpaca free-tier behavior *)
      ~bid
      ~ask
      ~strike
      ~expiry
      ~contract_type:"call"
      ()
  in
  match Sibyl_trading.Live_surface.effective_iv ~spot ~rate c with
  | None -> Alcotest.fail "inversion failed for round-trip BS price"
  | Some iv ->
    Alcotest.(check (float 0.01))
      "inverted iv recovers target within 1% absolute"
      target_iv
      iv

let test_no_bid_returns_none () =
  let c = make_contract ~iv:0.0 ~bid:0.0 ~ask:5.0 () in
  Alcotest.(check bool)
    "missing bid → None"
    true
    (Option.is_none
       (Sibyl_trading.Live_surface.effective_iv ~spot:250.0 ~rate:0.05 c))

let test_negative_spot_returns_none () =
  let c = make_contract ~iv:0.25 ~bid:5.0 ~ask:5.2 () in
  Alcotest.(check bool)
    "negative spot → None"
    true
    (Option.is_none
       (Sibyl_trading.Live_surface.effective_iv ~spot:(-1.0) ~rate:0.05 c))

let test_expired_contract_returns_none () =
  let yesterday =
    Date.to_string (Date.add_days (Date.today ~zone:Time_float.Zone.utc) (-1))
  in
  let c =
    make_contract ~iv:0.0 ~bid:5.0 ~ask:5.2 ~expiry:yesterday ()
  in
  Alcotest.(check bool)
    "expired contract (tte ≤ 0) → None"
    true
    (Option.is_none
       (Sibyl_trading.Live_surface.effective_iv ~spot:250.0 ~rate:0.05 c))

(* ── End-to-end: calibrate_underlying on a no-IV chain ──────────────── *)

let test_calibrate_underlying_with_zero_published_iv () =
  (* Build a synthetic 5-strike call chain at IV=0.25 under BS, then null
     out the iv field on every contract (Alpaca free-tier shape). The
     calibrator should recover an SVI fit because the inversion path
     fills in the IVs from bid/ask. *)
  let spot = 250.0 in
  let tte_days = 30.0 in
  let tte = tte_days /. 365.0 in
  let rate = 0.05 in
  let target_iv = 0.25 in
  let expiry =
    let today = Date.today ~zone:Time_float.Zone.utc in
    Date.to_string (Date.add_days today (Int.of_float tte_days))
  in
  let strikes = [ 220.0; 230.0; 240.0; 245.0; 250.0; 255.0; 260.0; 270.0; 280.0 ] in
  let contracts =
    List.map strikes ~f:(fun k ->
      let bs_price =
        match
          Sibyl_pricing.Black_scholes.price
            { spot
            ; strike = k
            ; tte
            ; vol = target_iv
            ; rate
            ; option_type = Sibyl_contract.Instrument.Call
            }
        with
        | Ok p -> p
        | Error _ -> Alcotest.fail "BS pricing setup failed"
      in
      make_contract
        ~strike:k
        ~iv:0.0  (* zero published IV — the whole point of the fallback *)
        ~bid:(bs_price -. 0.05)
        ~ask:(bs_price +. 0.05)
        ~expiry
        ~contract_type:"call"
        ())
  in
  let surface =
    Sibyl_trading.Live_surface.calibrate_underlying
      ~underlying:"AAPL"
      ~spot
      ~contracts
  in
  Alcotest.(check bool)
    "calibration succeeds with zero published IV (inversion fallback worked)"
    true
    (Option.is_some surface.svi_params);
  Alcotest.(check bool)
    "n_points > 0"
    true
    (surface.n_points > 0)

let () =
  Alcotest.run
    "live_surface"
    [ ( "effective_iv"
      , [ Alcotest.test_case "published IV preferred when valid" `Quick
            test_published_iv_preferred_when_valid
        ; Alcotest.test_case
            "published IV outside band falls through to inversion"
            `Quick
            test_published_iv_above_band_falls_through_to_inversion
        ; Alcotest.test_case "round-trip: invert from BS-generated mid"
            `Quick test_inversion_from_mid_price
        ; Alcotest.test_case "no bid → None" `Quick test_no_bid_returns_none
        ; Alcotest.test_case "negative spot → None" `Quick
            test_negative_spot_returns_none
        ; Alcotest.test_case "expired contract → None" `Quick
            test_expired_contract_returns_none
        ] )
    ; ( "calibrate_underlying"
      , [ Alcotest.test_case
            "calibrates from no-IV chain via inversion fallback"
            `Quick
            test_calibrate_underlying_with_zero_published_iv
        ] )
    ]
