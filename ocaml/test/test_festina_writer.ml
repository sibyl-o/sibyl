(** Tests for [Sibyl_trading.Festina_writer]. Verifies the IPC artifact
    shape Python expects in [score_ocaml_festina_cli.py:_live_scores]. *)

open! Core

let tmp_base () =
  let dir = sprintf "/tmp/sibyl_dx_test_festina_writer_%d" (Random.int 100000) in
  Core_unix.mkdir_p dir;
  dir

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

let () =
  Alcotest.run
    "festina_writer"
    [ ( "payload"
      , [ Alcotest.test_case "json shape matches Python contract" `Quick test_payload_json_shape
        ; Alcotest.test_case "uncalibrated dropped" `Quick test_uncalibrated_dropped
        ; Alcotest.test_case "write round-trips through atomic write" `Quick
            test_write_vol_term_round_trip
        ; Alcotest.test_case
            "term-structure sign: front > back for default SVI"
            `Quick
            test_term_structure_sign
        ] )
    ]
