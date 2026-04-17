(** Margin cache -- TTL-based balance caching.

    The trader refreshes the cache once per cycle by calling [refresh].
    Position limits and other consumers read via [get].
    [is_stale] allows callers to force a refresh when the cache exceeds TTL. *)

open! Core
open Sibyl_contract.Instrument

type t =
  { mutable balance : balance
  ; mutable fetched_at : Time_ns.t
  ; ttl_s : float
  }

(** Create a margin cache seeded with [initial_balance].
    @param ttl_s  staleness threshold in seconds (default 5.0). *)
let create ~initial_balance ?(ttl_s = 5.0) () =
  { balance = initial_balance
  ; fetched_at = Time_ns.now ()
  ; ttl_s
  }

(** Return the cached balance.  No staleness check -- the caller decides
    whether to call [refresh] first via [is_stale]. *)
let get t = t.balance

(** Replace the cached balance and reset the fetch timestamp. *)
let refresh t balance =
  t.balance <- balance;
  t.fetched_at <- Time_ns.now ()

(** Seconds elapsed since the last [refresh] (or creation). *)
let age_s t =
  Time_ns.Span.to_sec (Time_ns.diff (Time_ns.now ()) t.fetched_at)

(** [true] when the cache has not been refreshed within [ttl_s] seconds. *)
let is_stale t =
  Float.( >= ) (age_s t) t.ttl_s

(** Produce a JSON snapshot of the cached state. *)
let snapshot t : Yojson.Safe.t =
  `Assoc
    [ ("available_cents", `Int t.balance.available_cents)
    ; ("total_equity_cents", `Int t.balance.total_equity_cents)
    ; ("margin_used_cents", `Int t.balance.margin_used_cents)
    ; ("currency", `String (Sexp.to_string (sexp_of_currency t.balance.currency)))
    ; ("age_s", `Float (age_s t))
    ; ("is_stale", `Bool (is_stale t))
    ]
