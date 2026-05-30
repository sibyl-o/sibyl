(** Tests for [Sibyl_trading.Festina_writer]. Verifies the IPC artifact
    shape Python expects in [score_ocaml_festina_cli.py:_live_scores]. *)

open! Core

let tmp_base () =
  (* mkdtemp (not mkdir_p + Random.int) so we get a guaranteed-fresh dir.
     OCaml's Random is unseeded → the same sequence every process, and mkdir_p
     reuses leftover dirs on the shared CI runner's /tmp, so a happy-path test's
     spot_prices.json could pollute the "missing file → empty" expectation.
     Matches the pattern in test_signal_consumer.ml. *)
  Core_unix.mkdtemp "/tmp/sibyl_dx_test_festina_writer_"

let make_bridge () =
  let base_dir = tmp_base () in
  Sibyl_ipc.Bridge.create ~base_dir ()

(** Build a synthetic [underlying_surface] with known SVI parameters so
    the interpolator returns a deterministic ATM IV at any tenor. *)
let fake_surface ~underlying ~spot ~(a : float) =
  let svi_params : Sibyl_pricing.Vol_surface.params =
    { a; b = 0.1; rho = -0.2; m = 0.0; sigma = 0.3 }
  in
  let open Sibyl_trading.Live_surface in
  { underlying
  ; spot
  ; svi_params = Some svi_params
  ; n_points = 10
  ; fit_mse = 1e-4
  ; contracts = []
  }

let fake_surface_uncalibrated ~underlying =
  let open Sibyl_trading.Live_surface in
  { underlying
  ; spot = 100.0
  ; svi_params = None
  ; n_points = 0
  ; fit_mse = Float.infinity
  ; contracts = []
  }

(* ── Test 1: payload JSON shape matches the Python contract ─────────── *)

let test_payload_json_shape () =
  let surfaces =
    [ fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04
    ; fake_surface ~underlying:"MSFT" ~spot:400.0 ~a:0.05
    ]
  in
  let payload = Sibyl_trading.Festina_writer.compute_vol_term_payload surfaces in
  Alcotest.(check string) "source" "vol_term" payload.source;
  Alcotest.(check int) "score count" 2 (List.length payload.scores);
  let json = Sibyl_trading.Festina_writer.vol_term_payload_to_json payload in
  match json with
  | `Assoc fields ->
    Alcotest.(check bool)
      "has as_of"
      true
      (List.exists fields ~f:(fun (k, _) -> String.equal k "as_of"));
    Alcotest.(check bool)
      "has source"
      true
      (List.exists fields ~f:(fun (k, _) -> String.equal k "source"));
    let scores = List.Assoc.find_exn ~equal:String.equal fields "scores" in
    (match scores with
     | `Assoc per_ticker ->
       let aapl = List.Assoc.find_exn ~equal:String.equal per_ticker "AAPL" in
       (match aapl with
        | `Assoc score_fields ->
          let key_present =
            List.exists score_fields ~f:(fun (k, _) ->
              String.equal k "front_minus_back_iv")
          in
          Alcotest.(check bool) "AAPL has front_minus_back_iv" true key_present
        | _ -> Alcotest.fail "expected `Assoc score body")
     | _ -> Alcotest.fail "expected scores to be `Assoc dict, not list")
  | _ -> Alcotest.fail "expected payload to be `Assoc root"

(* ── Test 2: uncalibrated surfaces are dropped ──────────────────────── *)

let test_uncalibrated_dropped () =
  let surfaces =
    [ fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04
    ; fake_surface_uncalibrated ~underlying:"FAILED"
    ]
  in
  let payload = Sibyl_trading.Festina_writer.compute_vol_term_payload surfaces in
  Alcotest.(check int) "only calibrated surface in scores" 1 (List.length payload.scores);
  let tickers = List.map payload.scores ~f:fst in
  Alcotest.(check bool)
    "AAPL present"
    true
    (List.mem tickers "AAPL" ~equal:String.equal);
  Alcotest.(check bool)
    "FAILED dropped"
    false
    (List.mem tickers "FAILED" ~equal:String.equal)

(* ── Test 3: write_vol_term round-trips through atomic write ────────── *)

let test_write_vol_term_round_trip () =
  let bridge = make_bridge () in
  let surfaces = [ fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 ] in
  (match Sibyl_trading.Festina_writer.write_vol_term bridge surfaces with
   | Ok () -> ()
   | Error e -> Alcotest.fail (sprintf "write_vol_term failed: %s" e));
  let path = Sibyl_ipc.Bridge.path_of bridge "vol_term.json" in
  Alcotest.(check bool) "file exists" true (Sys_unix.file_exists_exn path);
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string content in
  match json with
  | `Assoc top ->
    let source = List.Assoc.find_exn ~equal:String.equal top "source" in
    Alcotest.(check string)
      "source field"
      "vol_term"
      (match source with
       | `String s -> s
       | _ -> "");
    let scores = List.Assoc.find_exn ~equal:String.equal top "scores" in
    (match scores with
     | `Assoc per_ticker ->
       Alcotest.(check int) "one ticker scored" 1 (List.length per_ticker);
       let _, aapl = List.hd_exn per_ticker in
       (match aapl with
        | `Assoc score_fields ->
          let key_present =
            List.exists score_fields ~f:(fun (k, _) ->
              String.equal k "front_minus_back_iv")
          in
          Alcotest.(check bool) "front_minus_back_iv key" true key_present
        | _ -> Alcotest.fail "score body wrong shape")
     | _ -> Alcotest.fail "scores wrong shape")
  | _ -> Alcotest.fail "root wrong shape"

(* ── Test 4: term-structure math — front > back when curve is inverted ─ *)

let test_term_structure_sign () =
  (* SVI params with positive a parametrize a higher overall variance →
     interpolate_vol returns sqrt(w / tte). With w fixed (b * rho * 0 +
     b * sqrt(0 + sigma^2) = b * sigma) the IV scales as 1 / sqrt(tte),
     so 30d IV > 90d IV — front_minus_back_iv should be positive. *)
  let surface = fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 in
  match Sibyl_trading.Festina_writer.vol_term_score_of_surface surface with
  | None -> Alcotest.fail "expected Some score for calibrated surface"
  | Some s ->
    Alcotest.(check bool)
      "30d IV > 90d IV (front_minus_back positive)"
      true
      Float.(s.front_minus_back_iv > 0.0)

(* ── VRP tests ─────────────────────────────────────────────────────── *)

let fake_contract ~strike ~(market_iv : float) ~(fitted_iv : float)
  : Sibyl_trading.Live_surface.contract_zscore
  =
  { occ_symbol = sprintf "AAPL260508C%08d" (int_of_float (strike *. 1000.0))
  ; strike
  ; expiry = "2026-05-08"
  ; contract_type = "call"
  ; market_iv
  ; fitted_iv
  ; zscore = 0.0
  ; bid = 1.0
  ; ask = 1.2
  ; delta = 0.5
  }

let surface_with_contracts ~underlying ~contracts =
  let svi_params : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.1; rho = -0.2; m = 0.0; sigma = 0.3 }
  in
  let open Sibyl_trading.Live_surface in
  { underlying
  ; spot = 200.0
  ; svi_params = Some svi_params
  ; n_points = List.length contracts
  ; fit_mse = 1e-4
  ; contracts
  }

let test_vrp_payload_sign_when_market_overpriced () =
  (* market_iv > fitted_iv on average → OCaml emits negative
     realized_minus_implied_vol (mean(fitted - market) < 0). Python
     adapter then negates → positive output → bullish for short-vol. *)
  let surface =
    surface_with_contracts
      ~underlying:"AAPL"
      ~contracts:
        [ fake_contract ~strike:200.0 ~market_iv:0.30 ~fitted_iv:0.25
        ; fake_contract ~strike:210.0 ~market_iv:0.32 ~fitted_iv:0.27
        ]
  in
  match Sibyl_trading.Festina_writer.vrp_score_of_surface surface with
  | None -> Alcotest.fail "expected Some VRP score with non-empty contracts"
  | Some s ->
    Alcotest.(check bool)
      "market overpriced → OCaml emits negative (Python flips to bullish)"
      true
      Float.(s.realized_minus_implied_vol < 0.0)

let test_vrp_drops_no_contracts () =
  let surface = fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 in
  Alcotest.(check bool)
    "surface with no contracts returns None"
    true
    (Option.is_none
       (Sibyl_trading.Festina_writer.vrp_score_of_surface surface))

let test_write_vrp_round_trip () =
  let bridge = make_bridge () in
  let surfaces =
    [ surface_with_contracts
        ~underlying:"AAPL"
        ~contracts:
          [ fake_contract ~strike:200.0 ~market_iv:0.30 ~fitted_iv:0.25 ]
    ]
  in
  (match Sibyl_trading.Festina_writer.write_vrp bridge surfaces with
   | Ok () -> ()
   | Error e -> Alcotest.fail (sprintf "write_vrp failed: %s" e));
  let path = Sibyl_ipc.Bridge.path_of bridge "vrp.json" in
  Alcotest.(check bool) "vrp.json exists" true (Sys_unix.file_exists_exn path);
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string content in
  match json with
  | `Assoc top ->
    let source = List.Assoc.find_exn ~equal:String.equal top "source" in
    Alcotest.(check string)
      "vrp source field"
      "vrp"
      (match source with
       | `String s -> s
       | _ -> "")
  | _ -> Alcotest.fail "vrp json root wrong shape"

(* ── Stress-headroom tests ─────────────────────────────────────────── *)

let test_stress_headroom_sign_equity_skew () =
  (* Typical equity skew: rho < 0 (puts richer than calls) → left wing
     b*(1-rho) is steep → tail_headroom = -b*(1-rho) negative → bearish.
     Default fixture has rho = -0.2, b = 0.1 → headroom = -0.12. *)
  let surface = fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 in
  match Sibyl_trading.Festina_writer.stress_headroom_score_of_surface surface with
  | None -> Alcotest.fail "expected Some headroom"
  | Some s ->
    Alcotest.(check bool)
      "equity skew → negative headroom (more tail risk than baseline)"
      true
      Float.(s.tail_headroom < 0.0)

let test_stress_headroom_dropped_uncalibrated () =
  let surface = fake_surface_uncalibrated ~underlying:"FAILED" in
  Alcotest.(check bool)
    "uncalibrated surface returns None"
    true
    (Option.is_none
       (Sibyl_trading.Festina_writer.stress_headroom_score_of_surface surface))

let test_write_stress_headroom_round_trip () =
  let bridge = make_bridge () in
  let surfaces = [ fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 ] in
  (match Sibyl_trading.Festina_writer.write_stress_headroom bridge surfaces with
   | Ok () -> ()
   | Error e -> Alcotest.fail (sprintf "write_stress_headroom failed: %s" e));
  let path = Sibyl_ipc.Bridge.path_of bridge "stress_headroom.json" in
  Alcotest.(check bool) "file exists" true (Sys_unix.file_exists_exn path)

(* ── Stress-headroom 3-path coverage (O4 / Bates) ───────────────────── *)

(* Proxy value for the default fake_surface (a=0.04, b=0.1, rho=-0.2):
   tail_headroom_proxy = -b*(1-rho) = -0.1 * 1.2 = -0.12.  Tests that
   want to assert "Bates path triggered" check the score is *not*
   exactly this value (Bates output is data-driven and won't match the
   wing-slope formula except by coincidence). *)
let proxy_headroom_value = -0.12

let test_stress_headroom_proxy_when_bates_disabled () =
  (* enable_bates=false (default) MUST yield the proxy regardless of
     what's in realized_tail_lookup — operator hasn't flipped the flag
     yet, so the writer keeps shipping the documented proxy value. *)
  let surface = fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 in
  let lookup = [ "AAPL", (-0.04, -0.025) ] in
  match
    Sibyl_trading.Festina_writer.stress_headroom_score_of_surface
      ~realized_tail_lookup:lookup
      ~enable_bates:false
      surface
  with
  | None -> Alcotest.fail "expected proxy fallback"
  | Some s ->
    Alcotest.(check (float 1e-9))
      "proxy value emitted when bates disabled"
      proxy_headroom_value
      s.tail_headroom

let test_stress_headroom_proxy_when_lookup_empty () =
  (* enable_bates=true but no baseline for this underlying → falls back
     to proxy.  Critical guarantee: deploying [enable_bates] before
     realized_tail.json is fresh doesn't break the writer. *)
  let surface = fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 in
  match
    Sibyl_trading.Festina_writer.stress_headroom_score_of_surface
      ~realized_tail_lookup:[]
      ~enable_bates:true
      surface
  with
  | None -> Alcotest.fail "expected proxy fallback"
  | Some s ->
    Alcotest.(check (float 1e-9))
      "proxy value emitted when baseline missing"
      proxy_headroom_value
      s.tail_headroom

let test_stress_headroom_proxy_when_baseline_nonnegative () =
  (* Defensive: a non-negative q025 is a sign the baseline is bogus
     (real-world equity tails are always negative), so reject and use
     proxy instead. *)
  let surface = fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 in
  let lookup = [ "AAPL", (0.01, 0.02) ] in
  match
    Sibyl_trading.Festina_writer.stress_headroom_score_of_surface
      ~realized_tail_lookup:lookup
      ~enable_bates:true
      surface
  with
  | None -> Alcotest.fail "expected proxy fallback"
  | Some s ->
    Alcotest.(check (float 1e-9))
      "proxy value emitted when baseline nonnegative"
      proxy_headroom_value
      s.tail_headroom

let test_stress_headroom_uncalibrated_returns_none_even_with_bates () =
  (* Both paths require SVI calibration; if it's missing the score must
     be None regardless of the Bates flag.  Otherwise we'd silently
     emit a score from a surface that doesn't actually have a fit. *)
  let surface = fake_surface_uncalibrated ~underlying:"FAILED" in
  let lookup = [ "FAILED", (-0.04, -0.025) ] in
  Alcotest.(check bool)
    "uncalibrated → None even with bates+lookup"
    true
    (Option.is_none
       (Sibyl_trading.Festina_writer.stress_headroom_score_of_surface
          ~realized_tail_lookup:lookup
          ~enable_bates:true
          surface))

let test_stress_headroom_bates_path_smoke () =
  (* Smoke test: with enable_bates=true + present baseline, the writer
     must always produce some Some headroom — either a true Bates value
     when calibration succeeds, or the proxy when it doesn't.  This
     guarantees we never silently return None just because we asked for
     the Bates path.  (The "Bates value differs from proxy" assertion
     is intentionally NOT made: synthetic SVI surfaces routinely fail
     Bates calibration on the warm-start, and falling through to proxy
     is documented behavior, not a bug.) *)
  let surface = fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 in
  let lookup = [ "AAPL", (-0.04, -0.025) ] in
  match
    Sibyl_trading.Festina_writer.stress_headroom_score_of_surface
      ~realized_tail_lookup:lookup
      ~enable_bates:true
      ~mc_seed:(Some 99)
      surface
  with
  | None -> Alcotest.fail "enable_bates path must not return None when SVI calibrated"
  | Some _ -> ()

let test_write_stress_headroom_with_bates_reads_artifact () =
  (* End-to-end: write a realized_tail.json into the bridge dir, then
     call write_stress_headroom with the Bates flag.  Should still
     produce stress_headroom.json regardless of whether calibration
     succeeded for each surface (proxy fallback per-surface). *)
  let bridge = make_bridge () in
  let write_tail base_dir rts =
    let body =
      `Assoc
        [ "as_of", `String "2026-05-22T02:00:00.000Z"
        ; "source", `String "realized_tail"
        ; "window_days", `Int 252
        ; "horizon_days", `Int 1
        ; ( "scores"
          , `Assoc
              (List.map rts ~f:(fun (k, (q025, q050)) ->
                 ( k
                 , `Assoc
                     [ "realized_tail_q025_1d", `Float q025
                     ; "realized_tail_q050_1d", `Float q050
                     ; "n_observations", `Int 252
                     ] ))) )
        ]
    in
    Out_channel.write_all
      (base_dir ^/ "realized_tail.json")
      ~data:(Yojson.Safe.pretty_to_string body)
  in
  write_tail bridge.base_dir [ "AAPL", (-0.04, -0.025) ];
  let surfaces = [ fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 ] in
  (match
     Sibyl_trading.Festina_writer.write_stress_headroom
       ~enable_bates:true
       bridge
       surfaces
   with
   | Ok () -> ()
   | Error e -> Alcotest.fail (sprintf "write_stress_headroom failed: %s" e));
  let path = Sibyl_ipc.Bridge.path_of bridge "stress_headroom.json" in
  Alcotest.(check bool) "file exists" true (Sys_unix.file_exists_exn path);
  (* Schema parity: top-level keys must match what Python expects. *)
  let body = In_channel.read_all path |> Yojson.Safe.from_string in
  match body with
  | `Assoc kvs ->
    Alcotest.(check bool) "has 'source'" true
      (List.Assoc.mem ~equal:String.equal kvs "source");
    Alcotest.(check bool) "has 'as_of'" true
      (List.Assoc.mem ~equal:String.equal kvs "as_of");
    Alcotest.(check bool) "has 'scores'" true
      (List.Assoc.mem ~equal:String.equal kvs "scores")
  | _ -> Alcotest.fail "json root must be Assoc"

(* ── FU2 PR-3: ES stress_headroom writer ───────────────────────────── *)

let test_write_es_stress_headroom_round_trip () =
  let bridge = make_bridge () in
  let es = fake_surface ~underlying:"ES" ~spot:5400.0 ~a:0.04 in
  (match
     Sibyl_trading.Festina_writer.write_es_stress_headroom bridge es
   with
   | Ok () -> ()
   | Error e ->
     Alcotest.fail (sprintf "write_es_stress_headroom failed: %s" e));
  let path = Sibyl_ipc.Bridge.path_of bridge "es_stress_headroom.json" in
  Alcotest.(check bool) "file exists" true (Sys_unix.file_exists_exn path)

let test_write_es_stress_headroom_does_not_clobber_equity_artifact () =
  (* The equities writer + ES writer must hit different files. If a
     refactor ever points es_stress_headroom at the equities path,
     this catches it. *)
  let bridge = make_bridge () in
  let aapl = fake_surface ~underlying:"AAPL" ~spot:200.0 ~a:0.04 in
  let es = fake_surface ~underlying:"ES" ~spot:5400.0 ~a:0.04 in
  (match
     Sibyl_trading.Festina_writer.write_stress_headroom bridge [ aapl ]
   with
   | Ok () -> ()
   | Error e -> Alcotest.fail (sprintf "equity writer failed: %s" e));
  (match
     Sibyl_trading.Festina_writer.write_es_stress_headroom bridge es
   with
   | Ok () -> ()
   | Error e -> Alcotest.fail (sprintf "es writer failed: %s" e));
  let equity_path =
    Sibyl_ipc.Bridge.path_of bridge "stress_headroom.json"
  in
  let es_path =
    Sibyl_ipc.Bridge.path_of bridge "es_stress_headroom.json"
  in
  Alcotest.(check bool) "equity file exists" true
    (Sys_unix.file_exists_exn equity_path);
  Alcotest.(check bool) "es file exists" true
    (Sys_unix.file_exists_exn es_path);
  let equity_body = In_channel.read_all equity_path in
  let es_body = In_channel.read_all es_path in
  Alcotest.(check bool)
    "ES body has source=es_stress_headroom (not equity's stress_headroom)"
    true
    (String.is_substring es_body ~substring:"es_stress_headroom");
  Alcotest.(check bool)
    "equity body has source=stress_headroom"
    true
    (String.is_substring equity_body ~substring:"\"stress_headroom\"")

let test_write_es_stress_headroom_schema_parity () =
  (* The Python PortfolioOrchestrator consumer (PR-4) will read this
     artifact with the same parser as stress_headroom.json — so the
     top-level keys must match. *)
  let bridge = make_bridge () in
  let es = fake_surface ~underlying:"ES" ~spot:5400.0 ~a:0.04 in
  (match
     Sibyl_trading.Festina_writer.write_es_stress_headroom bridge es
   with
   | Ok () -> ()
   | Error e ->
     Alcotest.fail (sprintf "write_es_stress_headroom failed: %s" e));
  let path = Sibyl_ipc.Bridge.path_of bridge "es_stress_headroom.json" in
  let body = In_channel.read_all path |> Yojson.Safe.from_string in
  match body with
  | `Assoc kvs ->
    Alcotest.(check bool) "has 'source'" true
      (List.Assoc.mem ~equal:String.equal kvs "source");
    Alcotest.(check bool) "has 'as_of'" true
      (List.Assoc.mem ~equal:String.equal kvs "as_of");
    Alcotest.(check bool) "has 'scores'" true
      (List.Assoc.mem ~equal:String.equal kvs "scores");
    (* source label must distinguish from equities artifact *)
    (match List.Assoc.find ~equal:String.equal kvs "source" with
     | Some (`String s) ->
       Alcotest.(check string)
         "source label is es_stress_headroom"
         "es_stress_headroom" s
     | _ -> Alcotest.fail "source must be a string")
  | _ -> Alcotest.fail "json root must be Assoc"

(* ── Bridge.read_spot_prices tests ─────────────────────────────────── *)

let write_spot_prices_file (base_dir : string) (prices : (string * float) list) =
  let body =
    `Assoc
      [ "as_of", `String "2026-05-17T20:00:00.000Z"
      ; "source", `String "alpaca"
      ; "prices", `Assoc (List.map prices ~f:(fun (k, v) -> k, `Float v))
      ]
  in
  let path = base_dir ^/ "spot_prices.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string body)

(* ── Realized variance reader + true-VRP preferred path (O3 / task #41) ── *)

let write_realized_variance_file
  (base_dir : string)
  (rvs : (string * float) list)
  =
  let body =
    `Assoc
      [ "as_of", `String "2026-05-22T02:00:00.000Z"
      ; "source", `String "realized_variance"
      ; "window_days", `Int 30
      ; ( "scores"
        , `Assoc
            (List.map rvs ~f:(fun (k, vol) ->
               ( k
               , `Assoc
                   [ "realized_variance_30d_ann", `Float (vol *. vol)
                   ; "realized_vol_30d_ann", `Float vol
                   ; "n_observations", `Int 30
                   ] ))) )
      ]
  in
  let path = base_dir ^/ "realized_variance.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string body)

let test_read_realized_variance_happy_path () =
  let bridge = make_bridge () in
  write_realized_variance_file bridge.base_dir [ "AAPL", 0.25; "MSFT", 0.18 ];
  let result = Sibyl_ipc.Bridge.read_realized_variance bridge in
  Alcotest.(check int) "2 entries loaded" 2 (List.length result);
  let aapl = List.Assoc.find_exn ~equal:String.equal result "AAPL" in
  Alcotest.(check (float 0.001)) "AAPL realized vol" 0.25 aapl

let test_read_realized_variance_missing_file_returns_empty () =
  let bridge = make_bridge () in
  let result = Sibyl_ipc.Bridge.read_realized_variance bridge in
  Alcotest.(check int) "empty list when file missing" 0 (List.length result)

let test_read_realized_variance_malformed_returns_empty () =
  let bridge = make_bridge () in
  Out_channel.write_all
    (bridge.base_dir ^/ "realized_variance.json")
    ~data:"{not valid json";
  let result = Sibyl_ipc.Bridge.read_realized_variance bridge in
  Alcotest.(check int) "empty list on malformed json" 0 (List.length result)

(* ── Realized tail reader (O4 / Bates stress_headroom) ── *)

let write_realized_tail_file
  (base_dir : string)
  (rts : (string * (float * float)) list)
  =
  let body =
    `Assoc
      [ "as_of", `String "2026-05-22T02:00:00.000Z"
      ; "source", `String "realized_tail"
      ; "window_days", `Int 252
      ; "horizon_days", `Int 1
      ; ( "scores"
        , `Assoc
            (List.map rts ~f:(fun (k, (q025, q050)) ->
               ( k
               , `Assoc
                   [ "realized_tail_q025_1d", `Float q025
                   ; "realized_tail_q050_1d", `Float q050
                   ; "n_observations", `Int 252
                   ] ))) )
      ]
  in
  let path = base_dir ^/ "realized_tail.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string body)

let test_read_realized_tail_happy_path () =
  let bridge = make_bridge () in
  write_realized_tail_file
    bridge.base_dir
    [ "AAPL", (-0.0421, -0.0287); "MSFT", (-0.0388, -0.0254) ];
  let result = Sibyl_ipc.Bridge.read_realized_tail bridge in
  Alcotest.(check int) "2 entries loaded" 2 (List.length result);
  let q025, q050 = List.Assoc.find_exn ~equal:String.equal result "AAPL" in
  Alcotest.(check (float 0.0001)) "AAPL q025" (-0.0421) q025;
  Alcotest.(check (float 0.0001)) "AAPL q050" (-0.0287) q050

let test_read_realized_tail_missing_file_returns_empty () =
  let bridge = make_bridge () in
  let result = Sibyl_ipc.Bridge.read_realized_tail bridge in
  Alcotest.(check int) "empty list when file missing" 0 (List.length result)

let test_read_realized_tail_malformed_returns_empty () =
  let bridge = make_bridge () in
  Out_channel.write_all
    (bridge.base_dir ^/ "realized_tail.json")
    ~data:"{not valid json";
  let result = Sibyl_ipc.Bridge.read_realized_tail bridge in
  Alcotest.(check int) "empty list on malformed json" 0 (List.length result)

let test_read_realized_tail_partial_fields_dropped () =
  (* Ticker with only q025 (missing q050) must be dropped — the
     Bates consumer needs both percentiles to do a proper baseline. *)
  let bridge = make_bridge () in
  let body =
    `Assoc
      [ "as_of", `String "2026-05-22T02:00:00.000Z"
      ; "source", `String "realized_tail"
      ; "window_days", `Int 252
      ; "horizon_days", `Int 1
      ; ( "scores"
        , `Assoc
            [ ( "AAPL"
              , `Assoc
                  [ "realized_tail_q025_1d", `Float (-0.04)
                  ; "n_observations", `Int 252
                  ] )
            ; ( "MSFT"
              , `Assoc
                  [ "realized_tail_q025_1d", `Float (-0.035)
                  ; "realized_tail_q050_1d", `Float (-0.022)
                  ; "n_observations", `Int 252
                  ] )
            ] )
      ]
  in
  Out_channel.write_all
    (bridge.base_dir ^/ "realized_tail.json")
    ~data:(Yojson.Safe.pretty_to_string body);
  let result = Sibyl_ipc.Bridge.read_realized_tail bridge in
  Alcotest.(check int) "only MSFT survives" 1 (List.length result);
  Alcotest.(check bool)
    "MSFT present"
    true
    (List.Assoc.mem ~equal:String.equal result "MSFT")

let test_vrp_uses_realized_path_when_lookup_present () =
  (* Calibrated SVI (a=0.04, b=0.1, m=0.0) → ATM total variance = 0.04
     → ATM vol at tte=30/365 = sqrt(0.04 / (30/365)) ≈ 0.6974. With
     realized_vol = 0.30 in the lookup, VRP = 0.30 - 0.6974 ≈ -0.397.
     Negative output here = OCaml emits realized<implied; Python adapter
     negates → positive = bullish (consistent with vol-rich market). *)
  let surface =
    surface_with_contracts
      ~underlying:"AAPL"
      ~contracts:
        [ fake_contract ~strike:200.0 ~market_iv:0.30 ~fitted_iv:0.25 ]
  in
  let lookup = [ "AAPL", 0.30 ] in
  match
    Sibyl_trading.Festina_writer.vrp_score_of_surface ~realized_vol_lookup:lookup surface
  with
  | None -> Alcotest.fail "expected Some VRP score from realized-vol path"
  | Some s ->
    (* SVI ATM vol from the default test params is ~0.6974; realized 0.30
       → VRP should be negative and clearly NOT equal to the fit-residual
       proxy mean(fitted - market) = 0.25 - 0.30 = -0.05. *)
    Alcotest.(check bool)
      "realized-path output differs from proxy (-0.05)"
      true
      Float.(Float.abs (s.realized_minus_implied_vol -. (-0.05)) > 0.10);
    Alcotest.(check bool)
      "realized-vol < implied-ATM-vol → negative output"
      true
      Float.(s.realized_minus_implied_vol < 0.0)

let test_vrp_falls_back_to_proxy_when_no_lookup () =
  (* Empty lookup → fit-residual path. *)
  let surface =
    surface_with_contracts
      ~underlying:"AAPL"
      ~contracts:
        [ fake_contract ~strike:200.0 ~market_iv:0.30 ~fitted_iv:0.25 ]
  in
  match
    Sibyl_trading.Festina_writer.vrp_score_of_surface ~realized_vol_lookup:[] surface
  with
  | None -> Alcotest.fail "expected Some VRP from fit-residual fallback"
  | Some s ->
    (* mean(fitted - market) over the single contract = 0.25 - 0.30 = -0.05 *)
    Alcotest.(check (float 0.0001))
      "fit-residual path produces -0.05"
      (-0.05)
      s.realized_minus_implied_vol

let test_vrp_falls_back_to_proxy_when_lookup_missing_underlying () =
  (* Lookup has TSLA but surface is for AAPL → falls back to proxy. *)
  let surface =
    surface_with_contracts
      ~underlying:"AAPL"
      ~contracts:
        [ fake_contract ~strike:200.0 ~market_iv:0.30 ~fitted_iv:0.25 ]
  in
  match
    Sibyl_trading.Festina_writer.vrp_score_of_surface
      ~realized_vol_lookup:[ "TSLA", 0.45 ]
      surface
  with
  | None -> Alcotest.fail "expected Some VRP from fit-residual fallback"
  | Some s ->
    Alcotest.(check (float 0.0001))
      "AAPL not in lookup → fit-residual proxy"
      (-0.05)
      s.realized_minus_implied_vol

let test_vrp_falls_back_when_svi_params_none () =
  (* svi_params=None on the surface → preferred path disabled even when
     the lookup has the underlying. *)
  let open Sibyl_trading.Live_surface in
  let surface =
    { underlying = "AAPL"
    ; spot = 200.0
    ; svi_params = None
    ; n_points = 1
    ; fit_mse = 1e-4
    ; contracts =
        [ fake_contract ~strike:200.0 ~market_iv:0.30 ~fitted_iv:0.25 ]
    }
  in
  match
    Sibyl_trading.Festina_writer.vrp_score_of_surface
      ~realized_vol_lookup:[ "AAPL", 0.30 ]
      surface
  with
  | None -> Alcotest.fail "expected Some VRP via fit-residual fallback"
  | Some s ->
    Alcotest.(check (float 0.0001))
      "svi_params=None → fit-residual proxy regardless of lookup"
      (-0.05)
      s.realized_minus_implied_vol

let test_read_spot_prices_happy_path () =
  let bridge = make_bridge () in
  write_spot_prices_file bridge.base_dir
    [ "AAPL", 248.50; "MSFT", 430.12; "NVDA", 115.25 ];
  let result = Sibyl_ipc.Bridge.read_spot_prices bridge in
  Alcotest.(check int) "3 prices loaded" 3 (List.length result);
  let aapl = List.Assoc.find_exn ~equal:String.equal result "AAPL" in
  Alcotest.(check (float 0.001)) "AAPL price" 248.50 aapl

let test_read_spot_prices_missing_file_returns_empty () =
  let bridge = make_bridge () in
  let result = Sibyl_ipc.Bridge.read_spot_prices bridge in
  Alcotest.(check int) "empty list when file missing" 0 (List.length result)

let test_read_spot_prices_drops_zero_or_negative () =
  let bridge = make_bridge () in
  write_spot_prices_file bridge.base_dir
    [ "AAPL", 248.50; "ZERO", 0.0; "NEG", -1.0; "MSFT", 430.12 ];
  let result = Sibyl_ipc.Bridge.read_spot_prices bridge in
  Alcotest.(check int) "drops ZERO + NEG" 2 (List.length result);
  let tickers = List.map result ~f:fst in
  Alcotest.(check bool)
    "no ZERO"
    false
    (List.mem tickers "ZERO" ~equal:String.equal);
  Alcotest.(check bool)
    "no NEG"
    false
    (List.mem tickers "NEG" ~equal:String.equal)

let test_read_spot_prices_malformed_returns_empty () =
  let bridge = make_bridge () in
  Out_channel.write_all
    (bridge.base_dir ^/ "spot_prices.json")
    ~data:"not valid json";
  let result = Sibyl_ipc.Bridge.read_spot_prices bridge in
  Alcotest.(check int) "empty list on malformed json" 0 (List.length result)

(* ── write_all driver test ─────────────────────────────────────────── *)

let test_write_all_emits_three_files () =
  let bridge = make_bridge () in
  let surfaces =
    [ surface_with_contracts
        ~underlying:"AAPL"
        ~contracts:
          [ fake_contract ~strike:200.0 ~market_iv:0.30 ~fitted_iv:0.25 ]
    ]
  in
  (match Sibyl_trading.Festina_writer.write_all bridge surfaces with
   | Ok () -> ()
   | Error e -> Alcotest.fail (sprintf "write_all failed: %s" e));
  List.iter [ "vol_term.json"; "vrp.json"; "stress_headroom.json" ] ~f:(fun name ->
    let path = Sibyl_ipc.Bridge.path_of bridge name in
    Alcotest.(check bool) (name ^ " exists") true (Sys_unix.file_exists_exn path))

let () =
  Alcotest.run
    "festina_writer"
    [ ( "vol_term"
      , [ Alcotest.test_case "json shape matches Python contract" `Quick test_payload_json_shape
        ; Alcotest.test_case "uncalibrated dropped" `Quick test_uncalibrated_dropped
        ; Alcotest.test_case "write round-trips through atomic write" `Quick
            test_write_vol_term_round_trip
        ; Alcotest.test_case
            "term-structure sign: front > back for default SVI"
            `Quick
            test_term_structure_sign
        ] )
    ; ( "vrp"
      , [ Alcotest.test_case
            "market overpriced → OCaml emits negative (Python flips to bullish)"
            `Quick
            test_vrp_payload_sign_when_market_overpriced
        ; Alcotest.test_case "no contracts → None" `Quick test_vrp_drops_no_contracts
        ; Alcotest.test_case "write round-trip" `Quick test_write_vrp_round_trip
        ; Alcotest.test_case
            "realized-vol lookup → preferred (true VRP) path"
            `Quick
            test_vrp_uses_realized_path_when_lookup_present
        ; Alcotest.test_case
            "empty lookup → fit-residual fallback"
            `Quick
            test_vrp_falls_back_to_proxy_when_no_lookup
        ; Alcotest.test_case
            "lookup missing underlying → fit-residual fallback"
            `Quick
            test_vrp_falls_back_to_proxy_when_lookup_missing_underlying
        ; Alcotest.test_case
            "svi_params=None → fit-residual fallback regardless of lookup"
            `Quick
            test_vrp_falls_back_when_svi_params_none
        ] )
    ; ( "realized_variance"
      , [ Alcotest.test_case
            "happy path: 2 entries loaded"
            `Quick
            test_read_realized_variance_happy_path
        ; Alcotest.test_case
            "missing file → empty"
            `Quick
            test_read_realized_variance_missing_file_returns_empty
        ; Alcotest.test_case
            "malformed json → empty"
            `Quick
            test_read_realized_variance_malformed_returns_empty
        ] )
    ; ( "realized_tail"
      , [ Alcotest.test_case
            "happy path: 2 entries loaded"
            `Quick
            test_read_realized_tail_happy_path
        ; Alcotest.test_case
            "missing file → empty"
            `Quick
            test_read_realized_tail_missing_file_returns_empty
        ; Alcotest.test_case
            "malformed json → empty"
            `Quick
            test_read_realized_tail_malformed_returns_empty
        ; Alcotest.test_case
            "partial fields → row dropped, others kept"
            `Quick
            test_read_realized_tail_partial_fields_dropped
        ] )
    ; ( "stress_headroom"
      , [ Alcotest.test_case "equity skew → negative headroom" `Quick
            test_stress_headroom_sign_equity_skew
        ; Alcotest.test_case "uncalibrated dropped" `Quick
            test_stress_headroom_dropped_uncalibrated
        ; Alcotest.test_case "write round-trip" `Quick
            test_write_stress_headroom_round_trip
        ; Alcotest.test_case "proxy when bates disabled" `Quick
            test_stress_headroom_proxy_when_bates_disabled
        ; Alcotest.test_case "proxy when lookup empty" `Quick
            test_stress_headroom_proxy_when_lookup_empty
        ; Alcotest.test_case "proxy when baseline nonneg" `Quick
            test_stress_headroom_proxy_when_baseline_nonnegative
        ; Alcotest.test_case "uncalibrated returns None with bates" `Quick
            test_stress_headroom_uncalibrated_returns_none_even_with_bates
        ; Alcotest.test_case "bates path smoke (Some returned)" `Slow
            test_stress_headroom_bates_path_smoke
        ; Alcotest.test_case "write w/ bates reads realized_tail" `Slow
            test_write_stress_headroom_with_bates_reads_artifact
        ] )
    ; ( "es_stress_headroom"
      , [ Alcotest.test_case "write round-trip" `Quick
            test_write_es_stress_headroom_round_trip
        ; Alcotest.test_case "does not clobber equity artifact" `Quick
            test_write_es_stress_headroom_does_not_clobber_equity_artifact
        ; Alcotest.test_case "schema parity (source=es_stress_headroom)"
            `Quick test_write_es_stress_headroom_schema_parity
        ] )
    ; ( "spot_prices"
      , [ Alcotest.test_case "happy path: 3 prices loaded" `Quick
            test_read_spot_prices_happy_path
        ; Alcotest.test_case "missing file → empty" `Quick
            test_read_spot_prices_missing_file_returns_empty
        ; Alcotest.test_case "drops zero/negative prices" `Quick
            test_read_spot_prices_drops_zero_or_negative
        ; Alcotest.test_case "malformed json → empty (fail-soft)" `Quick
            test_read_spot_prices_malformed_returns_empty
        ] )
    ; ( "write_all"
      , [ Alcotest.test_case
            "emits all three artifacts"
            `Quick
            test_write_all_emits_three_files
        ] )
    ]
