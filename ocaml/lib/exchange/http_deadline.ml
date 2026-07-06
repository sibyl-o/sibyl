open! Core
open Async

let default_http_timeout_s = 10.0

let with_deadline ?(label = "http") ~timeout_s f =
  match%bind Clock.with_timeout (sec timeout_s) (f ()) with
  | `Result r -> return r
  | `Timeout ->
    return (Error (sprintf "%s: request timed out after %.1fs" label timeout_s))
