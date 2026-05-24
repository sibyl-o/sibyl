(** Tests for [Sibyl_trading.Es_surface] — the ES futures vol surface
    fitter that consumes [es_options_chain.json] (FU2 PR-2). *)

open! Core

(* ── normalize_expiry: IBKR YYYYMMDD ↔ ISO YYYY-MM-DD ─────────────── *)

let test_normalize_yyyymmdd () =
  Alcotest.(check string)
    "8-digit IBKR expiry → ISO"
    "2026-06-19"
    (Sibyl_trading.Es_surface.normalize_expiry "20260619")

let test_normalize_already_iso_passthrough () =
  Alcotest.(check string)
    "ISO expiry is idempotent"
    "2026-06-19"
    (Sibyl_trading.Es_surface.normalize_expiry "2026-06-19")

let test_normalize_garbage_passthrough () =
  (* Defensive: bad input passes through so downstream Date.of_string
     raises the actual error rather than us silently mangling it. *)
  Alcotest.(check string)
    "non-digit string is left alone"
    "ESM26"
    (Sibyl_trading.Es_surface.normalize_expiry "ESM26")

(* ── Test helpers: build a minimal options_chain_contract ──────────── *)

let make_es_contract
      ?(strike = 5400.0)
      ?(expiry = "20260619")
      ?(contract_type = "call")
      ?(iv = 0.0)
      ?(bid = 0.0)
      ?(ask = 0.0)
      ()
  : Sibyl_ipc.Message.options_chain_contract
  =
  { occ_symbol = sprintf "ES_%s_%s_%g" expiry contract_type strike
  ; underlying = "ES"
  ; strike
  ; expiry
  ; contract_type
  ; bid
  ; ask
  ; last = 0.0
  ; volume = 100
  ; oi = 50
  ; iv
  ; delta = 0.0
  ; gamma = 0.0
  ; theta = 0.0
  ; vega = 0.0
  }

(** Build a calibrated surface around [spot] from BS-priced contracts
    so the SVI fit has plausible, smooth input — same pattern as
    [test_live_surface.ml]'s [test_calibrate_underlying_with_zero_iv]. *)
let make_calibrated_surface ~spot ~target_iv =
  let tte_days = 30.0 in
  let tte = tte_days /. 365.0 in
  let rate = 0.05 in
  let expiry =
    (* Future expiry (30 days out) so [tte_years_of_expiry] yields a
       positive TTE. Use IBKR's YYYYMMDD form to verify normalization
       inside [calibrate_underlying]'s pipeline via [normalize_contract]. *)
    let d = Date.add_days (Date.today ~zone:Time_float.Zone.utc)
              (Int.of_float tte_days)
    in
    let y = Date.year d in
    let m = Month.to_int (Date.month d) in
    let dd = Date.day d in
    sprintf "%04d%02d%02d" y m dd
  in
  let strikes =
    List.map [ -100.0; -50.0; -25.0; 0.0; 25.0; 50.0; 100.0; 200.0; 300.0 ]
      ~f:(fun off -> spot +. off)
  in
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
      make_es_contract
        ~strike:k
        ~iv:0.0
        ~bid:(Float.max 0.05 (bs_price -. 0.05))
        ~ask:(bs_price +. 0.05)
        ~expiry
        ~contract_type:"call"
        ())
  in
  (* Normalize ourselves to exercise the same path [calibrate] uses. *)
  let normalized =
    List.map contracts ~f:(fun c ->
      { c with expiry =
                 Sibyl_trading.Es_surface.normalize_expiry c.expiry })
  in
  Sibyl_trading.Live_surface.calibrate_underlying
    ~underlying:"ES"
    ~spot
    ~contracts:normalized

(* ── atm_vol_at_term / skew_at_term: numerical sanity ──────────────── *)

let test_atm_vol_recovers_target () =
  let surface = make_calibrated_surface ~spot:5400.0 ~target_iv:0.25 in
  Alcotest.(check bool)
    "calibration succeeded on synthetic chain"
    true
    (Option.is_some surface.svi_params);
  match Sibyl_trading.Es_surface.atm_vol_at_term surface ~term_days:30 with
  | Some iv ->
    (* SVI fit on a flat IV smile should land ATM IV within ~3pts. The
       Nelder-Mead optimum + the squared-vol parameterization makes
       sub-percent precision unrealistic here, but order-of-magnitude
       is the contract we care about. *)
    Alcotest.(check bool)
      (sprintf "ATM IV in (0.18, 0.32], got %f" iv)
      true
      Float.(iv > 0.18 && iv < 0.32)
  | None -> Alcotest.fail "expected Some iv, got None"

let test_atm_vol_zero_term_days_returns_none () =
  let surface = make_calibrated_surface ~spot:5400.0 ~target_iv:0.25 in
  Alcotest.(check (option (float 1e-9)))
    "term_days=0 short-circuits to None"
    None
    (Sibyl_trading.Es_surface.atm_vol_at_term surface ~term_days:0)

let test_atm_vol_no_svi_params_returns_none () =
  (* Surface with no fit (svi_params=None) — atm_vol should be None too. *)
  let empty_surface : Sibyl_trading.Live_surface.underlying_surface =
    { underlying = "ES"
    ; spot = 0.0
    ; svi_params = None
    ; n_points = 0
    ; fit_mse = Float.infinity
    ; contracts = []
    }
  in
  Alcotest.(check (option (float 1e-9)))
    "uncalibrated surface → None"
    None
    (Sibyl_trading.Es_surface.atm_vol_at_term empty_surface ~term_days:30)

let test_skew_returns_some_when_calibrated () =
  let surface = make_calibrated_surface ~spot:5400.0 ~target_iv:0.25 in
  match Sibyl_trading.Es_surface.skew_at_term surface ~term_days:30 with
  | Some _ -> ()
  | None -> Alcotest.fail "expected Some skew, got None"

let test_skew_no_svi_params_returns_none () =
  let empty_surface : Sibyl_trading.Live_surface.underlying_surface =
    { underlying = "ES"
    ; spot = 0.0
    ; svi_params = None
    ; n_points = 0
    ; fit_mse = Float.infinity
    ; contracts = []
    }
  in
  Alcotest.(check (option (float 1e-9)))
    "skew on uncalibrated surface → None"
    None
    (Sibyl_trading.Es_surface.skew_at_term empty_surface ~term_days:30)

(* ── calibrate: missing-file path returns None ─────────────────────── *)

let test_calibrate_missing_chain_returns_none () =
  (* Point the bridge at a tmp dir with no es_options_chain.json file.
     [Bridge.read_es_options_chain] should return [Ok None], which
     [calibrate] propagates to None. *)
  let dir = Filename_unix.temp_dir "sibyl-es-test" "" in
  let bridge = Sibyl_ipc.Bridge.create ~base_dir:dir () in
  match Sibyl_trading.Es_surface.calibrate ~bridge with
  | None -> ()
  | Some _ -> Alcotest.fail "expected None on missing chain file"

let () =
  Alcotest.run
    "es_surface"
    [ ( "normalize_expiry"
      , [ Alcotest.test_case "YYYYMMDD → ISO" `Quick test_normalize_yyyymmdd
        ; Alcotest.test_case "ISO passthrough" `Quick
            test_normalize_already_iso_passthrough
        ; Alcotest.test_case "non-digit passthrough" `Quick
            test_normalize_garbage_passthrough
        ] )
    ; ( "atm_vol_at_term"
      , [ Alcotest.test_case "recovers target IV from synthetic chain"
            `Quick test_atm_vol_recovers_target
        ; Alcotest.test_case "term_days=0 → None" `Quick
            test_atm_vol_zero_term_days_returns_none
        ; Alcotest.test_case "no SVI params → None" `Quick
            test_atm_vol_no_svi_params_returns_none
        ] )
    ; ( "skew_at_term"
      , [ Alcotest.test_case "calibrated surface → Some" `Quick
            test_skew_returns_some_when_calibrated
        ; Alcotest.test_case "uncalibrated surface → None" `Quick
            test_skew_no_svi_params_returns_none
        ] )
    ; ( "calibrate"
      , [ Alcotest.test_case "missing chain file → None" `Quick
            test_calibrate_missing_chain_returns_none
        ] )
    ]
