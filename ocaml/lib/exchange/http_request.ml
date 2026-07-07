open! Core
open Async

let with_breaker breaker ~label ~now (body : unit -> ('a, string) Result.t Deferred.t)
  : ('a, string) Result.t Deferred.t =
  match Circuit_breaker.before_request breaker ~now:(now ()) with
  | `Reject reason -> return (Error (sprintf "%s: %s" label reason))
  | `Allow ->
    let%bind r = body () in
    (match r with
     | Ok _ as ok -> Circuit_breaker.record_success breaker; return ok
     | Error _ as err -> Circuit_breaker.record_failure breaker ~now:(now ()); return err)

let run_attempt_with_deadline ~timeout_s (f : unit -> 'a Deferred.t)
  : [ `Result of 'a | `Timeout | `Exn of exn ] Deferred.t =
  match%bind Monitor.try_with ~run:`Now ~rest:`Log (fun () ->
    Clock.with_timeout (sec timeout_s) (f ()))
  with
  | Ok (`Result v) -> return (`Result v)
  | Ok `Timeout -> return `Timeout
  | Error exn -> return (`Exn exn)
