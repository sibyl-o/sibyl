(** Regime router — combines IPC direction + native vol into a unified regime_state.

    Priority: IPC regime.json (if fresh) -> default Neutral.
    Vol level always from native Vol_regime classification. *)

open! Core

(** Extract direction_probs tuple from IPC list.
    Expects [P(bull); P(neutral); P(bear)]; falls back to uniform. *)
let probs_of_list = function
  | [ a; b; c ] -> (a, b, c)
  | _ -> (0.333, 0.334, 0.333)

(** Resolve regime state: IPC primary, native vol fallback.

    - If IPC regime.json is fresh (not stale per [max_stale_s]): use
      direction from IPC, vol from native Vol_regime.
    - If IPC is stale or missing: use default Neutral direction, vol
      from native Vol_regime.
    - Vol level ALWAYS comes from native [Vol_regime.classify]. *)
let resolve ~bridge ~vol_regime ~max_stale_s =
  let vol_level = Vol_regime.classify vol_regime in
  let realized_vol = Vol_regime.realized_vol vol_regime in
  let now = Time_float.to_span_since_epoch (Time_float.now ())
            |> Time_float.Span.to_sec in
  let is_stale = Sibyl_ipc.Bridge.is_regime_stale bridge ~max_age_s:max_stale_s in
  if is_stale then
    { Regime.default_regime_state with
      vol_level
    ; realized_vol
    ; updated_at = now
    ; source = "default"
    }
  else
    match Sibyl_ipc.Bridge.read_regime bridge with
    | Ok (Some r) ->
      let direction = Regime.direction_of_int r.direction in
      let direction_probs = probs_of_list r.direction_probs in
      { Regime.direction
      ; direction_probs
      ; vol_level
      ; realized_vol
      ; updated_at = now
      ; source = "ipc"
      }
    | _ ->
      (* Read failed despite freshness check — fall back *)
      { Regime.default_regime_state with
        vol_level
      ; realized_vol
      ; updated_at = now
      ; source = "default"
      }
