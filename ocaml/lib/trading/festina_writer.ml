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
