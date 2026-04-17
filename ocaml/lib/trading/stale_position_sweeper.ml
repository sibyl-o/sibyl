(** Stale-position sweeper — daily purge of held-to-expiration entries.

    Strategies in this library track open positions in an [active] hashtable.
    The fills-counter pattern removes entries after a complete roundtrip
    (2×legs fills), but positions held to expiration never get those close
    fills — so without a sweep, the ticker stays permanently in [active],
    blocking re-entry forever.

    This module provides [purge_by_opened_at_string] for the strategies whose
    active-table value is an ISO8601 timestamp, and [purge_by_field] for
    strategies with a record-type value exposing an [opened_at] field.

    Safe to call frequently — it only does an O(N) scan of the active table
    where N is typically <10 open positions per strategy. *)

open! Core

(** Parse an ISO8601 timestamp string. Returns None on parse failure.
    Handles both ISO 8601 basic and extended forms. *)
let parse_iso_time s =
  try Some (Time_float.of_string_with_utc_offset s)
  with _ -> None

(** Purge entries from [active] whose value is an ISO8601 timestamp string
    older than [max_age_days]. Returns the list of purged keys so callers
    can synchronously remove them from a paired table (e.g. fills_counter). *)
let purge_by_opened_at_string
    ~(active : (string, string) Hashtbl.t)
    ~(max_age_days : float)
    () : string list =
  let now = Time_float.now () in
  let stale_keys =
    Hashtbl.fold active ~init:[] ~f:(fun ~key ~data acc ->
      match parse_iso_time data with
      | None -> acc  (* unparseable — leave alone *)
      | Some opened ->
        let age_days = Time_float.Span.to_day (Time_float.diff now opened) in
        if Float.(age_days > max_age_days) then key :: acc else acc)
  in
  List.iter stale_keys ~f:(fun k -> Hashtbl.remove active k);
  stale_keys

(** Purge entries from [active] where [get_opened_at record] returns an
    ISO8601 timestamp older than [max_age_days]. *)
let purge_by_field
    (type a)
    ~(active : (string, a) Hashtbl.t)
    ~(get_opened_at : a -> string)
    ~(max_age_days : float)
    () : string list =
  let now = Time_float.now () in
  let stale_keys =
    Hashtbl.fold active ~init:[] ~f:(fun ~key ~data acc ->
      match parse_iso_time (get_opened_at data) with
      | None -> acc
      | Some opened ->
        let age_days = Time_float.Span.to_day (Time_float.diff now opened) in
        if Float.(age_days > max_age_days) then key :: acc else acc)
  in
  List.iter stale_keys ~f:(fun k -> Hashtbl.remove active k);
  stale_keys

(** Default max age before a position is assumed expired.
    60 days covers the typical 45-DTE options trade + a few weeks buffer. *)
let default_max_age_days = 60.0
