(** Festina source-of-truth IPC writers.

    Produces the JSON artifacts that the Python-side scoring CLIs
    ([src/sibyl/cli/score_ocaml_festina_cli.py]) read when invoked with
    [--live]. Three sources ship:
    - [vol_term]        — front/back SVI ATM-IV term-structure.
    - [vrp]             — true VRP (realized − implied) when the
                          Python-side [realized_variance.json] is
                          present (PR #336/#341); fit-residual proxy
                          otherwise.
    - [stress_headroom] — Bates Monte Carlo tail compared against the
                          1y rolling baseline from [realized_tail.json]
                          (O4 / `claude/bates-writer-2026-05-22`) when
                          [--enable-bates] is on; SVI left-wing-slope
                          proxy otherwise.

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

(* ── Bates calibration grid (used by the preferred stress_headroom path) ── *)

let _bates_n_strikes = 15
let _bates_log_m_min = -0.30
let _bates_log_m_max = 0.10
let _bates_front_tte = 30.0 /. 365.0
let _bates_back_tte = 90.0 /. 365.0

(** Synthesize a 2-tenor × 15-strike vol-point grid by evaluating the
    already-calibrated SVI surface.  Two tenors break the λ/μ_J
    collinearity inherent in single-tenor Bates calibration. *)
let _synthesize_vol_grid_from_svi
    (svi : Sibyl_pricing.Vol_surface.params) (spot : float)
  : Sibyl_pricing.Vol_surface.vol_point list
  =
  let pts = ref [] in
  List.iter [ _bates_front_tte; _bates_back_tte ] ~f:(fun tte ->
    for i = 0 to _bates_n_strikes - 1 do
      let frac = Float.of_int i /. Float.of_int (_bates_n_strikes - 1) in
      let log_m = _bates_log_m_min +. (frac *. (_bates_log_m_max -. _bates_log_m_min)) in
      let strike = spot *. Float.exp log_m in
      match
        Sibyl_pricing.Vol_surface.interpolate_vol svi ~log_moneyness:log_m ~tte
      with
      | Some iv when Float.(iv > 0.0) ->
        pts :=
          { Sibyl_pricing.Vol_surface.strike
          ; tte_years = tte
          ; iv
          ; log_moneyness = log_m
          }
          :: !pts
      | _ -> ()
    done);
  !pts

(** [stress_headroom_score_of_surface ?realized_tail_lookup ?enable_bates s]:

    Three-path scorer.

    1. PREFERRED (Bates Monte Carlo) — when [enable_bates = true] AND
       the realized-tail baseline is present for this underlying AND
       the SVI surface is calibrated:

       a. Synthesize a 2-tenor × 15-strike vol-point grid from the
          calibrated SVI.
       b. Calibrate Bates ([Bates.calibrate]) to the grid using the
          live-surface default rate.
       c. Run [Bates.simulate_tail_loss] at the 1-day horizon at the
          1% quantile.
       d. Return [tail_headroom = simulated_tail - baseline_q025] —
          both are negative log-returns; their difference is negative
          when simulated tail risk exceeds the trailing-year baseline.

    2. PROXY (SVI left-wing slope) — otherwise:

           tail_headroom = -b·(1 - rho)

       Sign-consistent with path 1: more-negative wing slope or wider
       baseline-vs-current gap both push the score down → bearish.

    3. [None] when [s.svi_params] is uncalibrated, since both paths
       require an SVI fit.

    Python adapter does NOT negate this source: positive = bullish
    (more headroom than baseline / shallow wings), negative = bearish.

    The [mc_seed] knob exists for deterministic-replay testing; in
    production leave it [None] for system-entropy seeding. *)
let stress_headroom_score_of_surface
    ?(realized_tail_lookup : (string * (float * float)) list = [])
    ?(enable_bates = false)
    ?(rate = Live_surface.default_rate)
    ?(mc_seed : int option = None)
    (surface : Live_surface.underlying_surface)
  : stress_headroom_score option
  =
  let bates_path () =
    if not enable_bates
    then None
    else
      match
        ( List.Assoc.find
            ~equal:String.equal
            realized_tail_lookup
            surface.underlying
        , surface.svi_params )
      with
      | Some (q025, _q050), Some svi when Float.(q025 < 0.0) ->
        let pts = _synthesize_vol_grid_from_svi svi surface.spot in
        if List.length pts < 8
        then None
        else begin
          match Sibyl_pricing.Bates.calibrate pts ~spot:surface.spot ~rate with
          | None -> None
          | Some bates ->
            (match
               Sibyl_pricing.Bates.simulate_tail_loss
                 bates
                 ~rate
                 ~tte:(1.0 /. 252.0)
                 ~quantile:0.01
                 ~seed:mc_seed
                 ()
             with
             | None -> None
             | Some simulated_tail ->
               let headroom = simulated_tail -. q025 in
               (* Defense-in-depth (2026-05-27): even after the
                  calibrator's parameter bounds + the simulator's
                  -1.0 floor, a tail_headroom whose magnitude exceeds
                  1.0 is implausible — it'd mean the surface implies
                  the 1-day tail-loss is wildly worse than the 1y
                  realized baseline. Drop the Bates path entirely
                  and fall through to the SVI-wing proxy. Reduces
                  production noise from outliers that slip past the
                  upstream gates. *)
               if Float.(Float.abs headroom > 1.0)
               then None
               else Some { tail_headroom = headroom })
        end
      | _ -> None
  in
  match bates_path () with
  | Some _ as r -> r
  | None ->
    (match surface.svi_params with
     | None -> None
     | Some p ->
       let proxy = -.(p.b *. (1.0 -. p.rho)) in
       (* 2026-05-27: the SVI-wing proxy has no upper bound either —
          an SVI fit with b=70 on a thin/illiquid surface yields a
          proxy of -70 with no warning. Same physical-plausibility
          argument as the Bates path: a tail_headroom magnitude > 1.0
          means the model is broken, not that the market is in
          extremis. Drop the row entirely so the downstream consumer
          sees a missing entry (and reverts to zero contribution)
          rather than a wild outlier. *)
       if Float.(Float.abs proxy > 1.0)
       then None
       else Some { tail_headroom = proxy })

let compute_stress_headroom_payload
    ?(realized_tail_lookup : (string * (float * float)) list = [])
    ?(enable_bates = false)
    ?(rate = Live_surface.default_rate)
    (surfaces : Live_surface.underlying_surface list)
  : stress_headroom_payload
  =
  let scores =
    List.filter_map surfaces ~f:(fun s ->
      match
        stress_headroom_score_of_surface
          ~realized_tail_lookup
          ~enable_bates
          ~rate
          s
      with
      | Some score -> Some (s.underlying, score)
      | None -> None)
  in
  { as_of = now_iso (); source = "stress_headroom"; scores }

let write_stress_headroom
      ?(enable_bates = false)
      ?(rate = Live_surface.default_rate)
      (bridge : Sibyl_ipc.Bridge.t)
      (surfaces : Live_surface.underlying_surface list)
  : (unit, string) Result.t
  =
  (* Read the Python-side realized-tail artifact (O4 / Phase 1). Empty
     list when missing/malformed → stress_headroom_score_of_surface
     falls back to the SVI-wing proxy cleanly. *)
  let realized_tail_lookup = Sibyl_ipc.Bridge.read_realized_tail bridge in
  let payload =
    compute_stress_headroom_payload
      ~realized_tail_lookup
      ~enable_bates
      ~rate
      surfaces
  in
  let json = stress_headroom_payload_to_json payload in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  let path = Sibyl_ipc.Bridge.path_of bridge "stress_headroom.json" in
  Sibyl_ipc.Bridge.atomic_write ~path ~content

(* ── ES futures stress headroom (FU2 PR-3) ──────────────────────────── *)

(** [write_es_stress_headroom ?enable_bates bridge es_surface]: writes
    [es_stress_headroom.json] alongside [stress_headroom.json]. The ES
    artifact uses the SAME Bates-vs-proxy machinery as the equities
    path — only the surface input and the output file path differ.

    Defaulted to [enable_bates = false] so the substrate ships safe; the
    CLI flips it on under the [SIBYL_FESTINA_ES_BATES_ENABLED=1] env
    gate. See [docs/runbooks/es_bates_shadow_soak.md] for the soak
    procedure. *)
let write_es_stress_headroom
      ?(enable_bates = false)
      ?(rate = Live_surface.default_rate)
      (bridge : Sibyl_ipc.Bridge.t)
      (es_surface : Live_surface.underlying_surface)
  : (unit, string) Result.t
  =
  let realized_tail_lookup = Sibyl_ipc.Bridge.read_realized_tail bridge in
  let base =
    compute_stress_headroom_payload
      ~realized_tail_lookup
      ~enable_bates
      ~rate
      [ es_surface ]
  in
  (* Differentiate from the equities artifact so consumers (Python
     PortfolioOrchestrator in PR-4) can tell which surface produced
     the score. *)
  let payload = { base with source = "es_stress_headroom" } in
  let json = stress_headroom_payload_to_json payload in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  let path = Sibyl_ipc.Bridge.path_of bridge "es_stress_headroom.json" in
  Sibyl_ipc.Bridge.atomic_write ~path ~content

(* ── Write-all driver ───────────────────────────────────────────────── *)

(** Write all three Festina source artifacts in a single pass. Returns
    [Ok ()] only if every writer succeeded; on first error returns
    [Error msg] without rolling back already-written artifacts (atomic
    writes are per-file; cross-file atomicity isn't a contract the
    Python adapters expect).

    [enable_bates] gates the true-Bates path inside the
    [stress_headroom] writer; when [false] the writer still emits
    [stress_headroom.json] using the documented SVI-wing proxy. *)
let write_all
      ?(tte_front_days = 30.0)
      ?(tte_back_days = 90.0)
      ?(enable_bates = false)
      (bridge : Sibyl_ipc.Bridge.t)
      (surfaces : Live_surface.underlying_surface list)
  : (unit, string) Result.t
  =
  match write_vol_term ~tte_front_days ~tte_back_days bridge surfaces with
  | Error e -> Error e
  | Ok () ->
    (match write_vrp bridge surfaces with
     | Error e -> Error e
     | Ok () -> write_stress_headroom ~enable_bates bridge surfaces)
