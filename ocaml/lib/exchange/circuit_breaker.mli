(** Per-connection circuit breaker for exchange HTTP: trips after N consecutive
    request failures, fails fast while open, allows one probe after a cooldown.
    Synchronous/pure; caller supplies [now] so cooldown is testable. Designed
    for sequential use (the cycle engine issues one request at a time). *)
open! Core

type t

val create : ?max_consecutive_failures:int -> ?cooldown_s:float -> unit -> t

(** [`Allow] to proceed (transitions Open->Half_open once the cooldown elapsed),
    or [`Reject reason] to fail fast without a network call. *)
val before_request : t -> now:Time_ns.t -> [ `Allow | `Reject of string ]

val record_success : t -> unit
val record_failure : t -> now:Time_ns.t -> unit
val state : t -> [ `Closed | `Open | `Half_open ]
