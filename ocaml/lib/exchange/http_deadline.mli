(** Bound a single async request by a wall-clock deadline. On timeout the
    in-flight deferred is abandoned (Async cannot force-cancel it, but the
    caller stops waiting) and an Error is returned. Used per HTTP *attempt*
    inside the transport's retry loop. *)
open! Core
open Async

val default_http_timeout_s : float

val with_deadline :
  ?label:string
  -> timeout_s:float
  -> (unit -> ('a, string) Result.t Deferred.t)
  -> ('a, string) Result.t Deferred.t
