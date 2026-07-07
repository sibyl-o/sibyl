open! Core
open Async

(* Guard a whole request through a breaker: one record per call. Reject fast
   (Error "<label>: <reason>") while open; else run [body], record success on
   Ok / failure on Error. *)
val with_breaker :
  Circuit_breaker.t -> label:string -> now:(unit -> Time_ns.t)
  -> (unit -> ('a, string) Result.t Deferred.t)
  -> ('a, string) Result.t Deferred.t

(* Bound one HTTP attempt: run [f] (a transport-specific cohttp-call + body
   read) under a deadline, catching a raised connection exn. Returns
   `Result of the value, or `Timeout. Never raises. *)
val run_attempt_with_deadline :
  timeout_s:float
  -> (unit -> 'a Deferred.t)
  -> [ `Result of 'a | `Timeout | `Exn of exn ] Deferred.t
