(** Festina source-of-truth IPC writers.

    Produces the JSON artifacts that the Python-side scoring CLIs
    ([src/sibyl/cli/score_ocaml_festina_cli.py]) read when invoked with
    [--live]. As of 2026-05, this module ships the [vol_term] writer
    only; [vrp] (variance risk premium) and [stress_headroom] (Heston
    tail-risk) writers are explicit follow-ups because their inputs
    (realized vol series, Heston/Rough-Heston tail simulator) are not
    yet wired into the OCaml live-surface job.

    JSON schema (matches [_live_scores] in the Python CLI):
    {
      "as_of": "2026-05-17T16:35:00.000000Z",
      "source": "vol_term",
      "scores": {
        "AAPL": {"front_minus_back_iv":  0.012},
        "MSFT": {"front_minus_back_iv": -0.004},
        ...
      }
    }

    The Python adapter ([_vol_term_primary] in
    score_ocaml_festina_cli.py) negates the value so that positive →
    contango (bullish for short-vol carry). The OCaml side emits the
    raw [front_iv - back_iv] difference and lets the Python adapter
    apply the sign convention.

    Atomic writes go through [Sibyl_ipc.Bridge.atomic_write] (tmp +
    rename), matching every other IPC writer in this codebase. *)

open! Core

(** Per-ticker score payload. Today: just the vol_term scalar; future
    fields can be added as additional sources land. *)
type vol_term_score = { front_minus_back_iv : float }

type vol_term_payload =
  { as_of : string
  ; source : string
  ; scores : (string * vol_term_score) list
  }

let vol_term_score_to_json (s : vol_term_score) : Yojson.Safe.t =
  `Assoc [ "front_minus_back_iv", `Float s.front_minus_back_iv ]

(** Encode the payload as a JSON object whose [scores] field is a
    string-keyed dict (matches the Python expectation, not the default
    [ppx_yojson_conv] list-of-pairs layout). *)
let vol_term_payload_to_json (p : vol_term_payload) : Yojson.Safe.t =
  let scores_obj =
    `Assoc (List.map p.scores ~f:(fun (k, v) -> k, vol_term_score_to_json v))
  in
  `Assoc
    [ "as_of", `String p.as_of
    ; "source", `String p.source
    ; "scores", scores_obj
    ]

let now_iso () =
  let now = Time_float.now () in
  Time_float.to_string_iso8601_basic now ~zone:Time_float.Zone.utc

(** Sample ATM ([log_moneyness = 0]) implied vol from a calibrated SVI
    surface at the requested time-to-expiry (days). Returns [None] when
    the underlying didn't calibrate or the interpolator rejects the
    point (e.g. tte <= 0). *)
let atm_iv_at_days (surface : Live_surface.underlying_surface) ~(tte_days : float)
  : float option
  =
  match surface.svi_params with
  | None -> None
  | Some params ->
    Sibyl_pricing.Vol_surface.interpolate_vol
      params
      ~log_moneyness:0.0
      ~tte:(tte_days /. 365.0)

(** [vol_term_score_of_surface s] = front_atm_iv - back_atm_iv. Defaults
    to 30d front vs 90d back, matching standard CBOE term-structure
    conventions. Returns [None] if either tenor can't be priced. *)
let vol_term_score_of_surface
      ?(tte_front_days = 30.0)
      ?(tte_back_days = 90.0)
      (surface : Live_surface.underlying_surface)
  : vol_term_score option
  =
  match
    ( atm_iv_at_days surface ~tte_days:tte_front_days
    , atm_iv_at_days surface ~tte_days:tte_back_days )
  with
  | Some front, Some back -> Some { front_minus_back_iv = front -. back }
  | _ -> None

(** Build a [vol_term_payload] for a batch of calibrated surfaces.
    Underlyings without a usable score are silently dropped — the
    Python-side min-coverage guard logs the gap, no need to emit zero
    rows here. *)
let compute_vol_term_payload
      ?(tte_front_days = 30.0)
      ?(tte_back_days = 90.0)
      (surfaces : Live_surface.underlying_surface list)
  : vol_term_payload
  =
  let scores =
    List.filter_map surfaces ~f:(fun s ->
      match vol_term_score_of_surface ~tte_front_days ~tte_back_days s with
      | Some score -> Some (s.underlying, score)
      | None -> None)
  in
  { as_of = now_iso (); source = "vol_term"; scores }

(** Write [vol_term.json] into the bridge's base_dir via atomic
    tmp+rename. Picks up the IPC base from [bridge] so test fixtures
    and production share the same path resolution. *)
let write_vol_term
      ?(tte_front_days = 30.0)
      ?(tte_back_days = 90.0)
      (bridge : Sibyl_ipc.Bridge.t)
      (surfaces : Live_surface.underlying_surface list)
  : (unit, string) Result.t
  =
  let payload = compute_vol_term_payload ~tte_front_days ~tte_back_days surfaces in
  let json = vol_term_payload_to_json payload in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  let path = Sibyl_ipc.Bridge.path_of bridge "vol_term.json" in
  Sibyl_ipc.Bridge.atomic_write ~path ~content

(* ── VRP (variance risk premium) ────────────────────────────────────── *)

(** Per-ticker payload for the [vrp] source. The field name matches what
    [_vrp_primary] in score_ocaml_festina_cli.py reads. *)
type vrp_score = { realized_minus_implied_vol : float }

type vrp_payload =
  { as_of : string
  ; source : string
  ; scores : (string * vrp_score) list
  }

let vrp_score_to_json (s : vrp_score) : Yojson.Safe.t =
  `Assoc [ "realized_minus_implied_vol", `Float s.realized_minus_implied_vol ]

let vrp_payload_to_json (p : vrp_payload) : Yojson.Safe.t =
  let scores_obj =
    `Assoc (List.map p.scores ~f:(fun (k, v) -> k, vrp_score_to_json v))
  in
  `Assoc
    [ "as_of", `String p.as_of
    ; "source", `String p.source
    ; "scores", scores_obj
    ]

(** [vrp_score_of_surface ?realized_vol_lookup s]: two-path VRP scorer.

    PREFERRED PATH — when [realized_vol_lookup] contains the underlying
    AND [s.svi_params] is fitted, returns the *true* VRP:

        vrp_true = realized_vol_30d - SVI_atm_iv(tte=30/365)

    where SVI_atm is evaluated at log_moneyness=0 and tte=30 calendar
    days expressed in years. Both sides at the same 30d horizon
    (the realized-variance artifact is tagged window_days=30).

    Positive output = realized exceeds implied = vol-sellers paying a
    premium (consistent with Python's [_vrp_primary] sign convention,
    which negates before consumption so positive = bullish for short-vol).

    FALLBACK PATH — when the lookup is empty, doesn't have this
    underlying, or [s.svi_params] is None, returns the original
    fit-residual proxy:

        proxy = mean(fitted_iv - market_iv)

    The two-path structure means the Python-side
    [scripts/realized_variance_service.py] (PR #336) can deploy
    independently of this OCaml change. *)
let vrp_score_of_surface
  ?(realized_vol_lookup : (string * float) list = [])
  (surface : Live_surface.underlying_surface)
  : vrp_score option
  =
  let preferred =
    match
      ( List.Assoc.find ~equal:String.equal realized_vol_lookup surface.underlying
      , surface.svi_params )
    with
    | Some realized_vol, Some params when Float.(realized_vol > 0.0) ->
      let tte = 30.0 /. 365.0 in
      (match
         Sibyl_pricing.Vol_surface.interpolate_vol params ~log_moneyness:0.0 ~tte
       with
       | Some atm_iv when Float.(atm_iv > 0.0) ->
         Some { realized_minus_implied_vol = realized_vol -. atm_iv }
       | _ -> None)
    | _ -> None
  in
  match preferred with
  | Some _ -> preferred
  | None ->
    (match surface.contracts with
     | [] -> None
     | contracts ->
       let diffs =
         List.filter_map contracts ~f:(fun c ->
           if Float.(c.market_iv <= 0.0 || c.fitted_iv <= 0.0)
           then None
           else Some (c.fitted_iv -. c.market_iv))
       in
       if List.is_empty diffs
       then None
       else (
         let mean =
           List.fold diffs ~init:0.0 ~f:( +. ) /. Float.of_int (List.length diffs)
         in
         Some { realized_minus_implied_vol = mean }))

let compute_vrp_payload
  ?(realized_vol_lookup : (string * float) list = [])
  (surfaces : Live_surface.underlying_surface list)
  : vrp_payload
  =
  let scores =
    List.filter_map surfaces ~f:(fun s ->
      match vrp_score_of_surface ~realized_vol_lookup s with
      | Some score -> Some (s.underlying, score)
      | None -> None)
  in
  { as_of = now_iso (); source = "vrp"; scores }

let write_vrp
      (bridge : Sibyl_ipc.Bridge.t)
      (surfaces : Live_surface.underlying_surface list)
  : (unit, string) Result.t
  =
  (* Read the Python-side realized-variance artifact (PR #336). Empty
     list when missing/malformed → vrp_score_of_surface falls back to
     the fit-residual proxy cleanly. *)
  let realized_vol_lookup = Sibyl_ipc.Bridge.read_realized_variance bridge in
  let payload = compute_vrp_payload ~realized_vol_lookup surfaces in
  let json = vrp_payload_to_json payload in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  let path = Sibyl_ipc.Bridge.path_of bridge "vrp.json" in
  Sibyl_ipc.Bridge.atomic_write ~path ~content

(* ── Stress headroom (tail-risk budget) ─────────────────────────────── *)

type stress_headroom_score = { tail_headroom : float }

type stress_headroom_payload =
  { as_of : string
  ; source : string
  ; scores : (string * stress_headroom_score) list
  }

let stress_headroom_score_to_json (s : stress_headroom_score) : Yojson.Safe.t =
  `Assoc [ "tail_headroom", `Float s.tail_headroom ]

let stress_headroom_payload_to_json (p : stress_headroom_payload) : Yojson.Safe.t =
  let scores_obj =
    `Assoc
      (List.map p.scores ~f:(fun (k, v) -> k, stress_headroom_score_to_json v))
  in
  `Assoc
    [ "as_of", `String p.as_of
    ; "source", `String p.source
    ; "scores", scores_obj
    ]

(** [stress_headroom_score_of_surface s]:

    PROXY ONLY. True stress headroom would compare the SVI/Heston tail
    against a historical baseline (e.g. mean tail-loss over the last
    year). OCaml doesn't have a tail simulator wired in yet, so we use
    the SVI left-wing slope as a faster proxy:

        left_wing_slope  = b * (1 - rho)   (steep left tail = high)
        right_wing_slope = b * (1 + rho)   (steep right tail = high)
        tail_headroom    = -(left_wing_slope) = -b * (1 - rho)

    Sign mapping (Python adapter does NOT negate this source):
    - rho < 0 (typical equity skew, left-skewed surface) and b large:
      left wing steep, tail_headroom negative → bearish (more tail risk
      than baseline). ✓
    - rho ≈ 0, b small: shallow wings → tail_headroom near zero →
      neutral. ✓

    Replace with a real Heston/Rough-Heston tail comparison once that
    simulator is wired in.

    Returns [None] when the surface didn't calibrate. *)
let stress_headroom_score_of_surface (surface : Live_surface.underlying_surface)
  : stress_headroom_score option
  =
  match surface.svi_params with
  | None -> None
  | Some p -> Some { tail_headroom = -.(p.b *. (1.0 -. p.rho)) }

let compute_stress_headroom_payload
      (surfaces : Live_surface.underlying_surface list)
  : stress_headroom_payload
  =
  let scores =
    List.filter_map surfaces ~f:(fun s ->
      match stress_headroom_score_of_surface s with
      | Some score -> Some (s.underlying, score)
      | None -> None)
  in
  { as_of = now_iso (); source = "stress_headroom"; scores }

let write_stress_headroom
      (bridge : Sibyl_ipc.Bridge.t)
      (surfaces : Live_surface.underlying_surface list)
  : (unit, string) Result.t
  =
  let payload = compute_stress_headroom_payload surfaces in
  let json = stress_headroom_payload_to_json payload in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  let path = Sibyl_ipc.Bridge.path_of bridge "stress_headroom.json" in
  Sibyl_ipc.Bridge.atomic_write ~path ~content

(* ── Write-all driver ───────────────────────────────────────────────── *)

(** Write all three Festina source artifacts in a single pass. Returns
    [Ok ()] only if every writer succeeded; on first error returns
    [Error msg] without rolling back already-written artifacts (atomic
    writes are per-file; cross-file atomicity isn't a contract the
    Python adapters expect). *)
let write_all
      ?(tte_front_days = 30.0)
      ?(tte_back_days = 90.0)
      (bridge : Sibyl_ipc.Bridge.t)
      (surfaces : Live_surface.underlying_surface list)
  : (unit, string) Result.t
  =
  match write_vol_term ~tte_front_days ~tte_back_days bridge surfaces with
  | Error e -> Error e
  | Ok () ->
    (match write_vrp bridge surfaces with
     | Error e -> Error e
     | Ok () -> write_stress_headroom bridge surfaces)
