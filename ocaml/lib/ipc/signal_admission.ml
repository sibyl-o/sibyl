(** Shared admission for the two actual ML-signal readers. The queue is local,
    untrusted evidence; envelope freshness never substitutes for signal freshness. *)
open! Core

let default_max_age_s = 300.

let validate_max_age_s value =
  if not (Float.is_finite value) || Float.(value <= 0.) then
    invalid_arg "signal max_age_s must be finite and positive"

let valid_confidence value =
  Float.is_finite value && Float.(value >= 0. && value <= 1.)

let parse_timestamp value =
  (* No epoch or implicit-UTC fallback: the writer must declare its timezone. *)
  Option.try_with (fun () -> Time_ns.of_string_with_utc_offset value)

let parse_side value =
  match String.uppercase value with
  | "BUY" -> Some Sibyl_contract.Instrument.Buy
  | "SELL" -> Some Sibyl_contract.Instrument.Sell
  | _ -> None

type admitted =
  { signal : Message.ml_signal
  ; created_at : Time_ns.t
  ; side : Sibyl_contract.Instrument.side
  }

let fresh ~now ~max_age_s stamp =
  let age = Time_ns.Span.to_sec (Time_ns.diff now stamp) in
  Float.is_finite age && Float.(age >= 0. && age <= max_age_s)

let admit_queue ~now ~max_age_s (queue : Message.signal_queue) =
  validate_max_age_s max_age_s;
  match parse_timestamp queue.updated_at with
  | None -> []
  | Some envelope when not (fresh ~now ~max_age_s envelope) -> []
  | Some envelope ->
    List.filter_map queue.signals ~f:(fun signal ->
      match parse_timestamp signal.created_at, parse_side signal.side with
      | Some created_at, Some side
        when valid_confidence signal.confidence
          && fresh ~now ~max_age_s created_at
          && Time_ns.(created_at <= envelope) ->
        Some { signal; created_at; side }
      | _ -> None)
