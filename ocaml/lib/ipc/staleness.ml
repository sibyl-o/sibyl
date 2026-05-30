(** OCaml-5 effect-based IPC staleness circuit-breaker (roadmap D2).

    Audited gap: [trader.ml] only LOGS heartbeat/file staleness
    (`ipc_heartbeat_stale`, `ipc_files_missing`); it never trips a breaker, so a
    stalled Python side leaves OCaml acting on stale IPC indefinitely.

    This lifts the breaker decision OUT of every read site. Code performs
    {!read_ipc} to read an IPC value; {!with_circuit_breaker} interprets each
    read's freshness and, after [max_consecutive] stale/missing reads in a row,
    TRIPS: it fires [on_trip] once (e.g. write halt / scale to zero) and returns
    [None] for every subsequent read in the scope. A single [Fresh] read resets
    the counter.

    Why an effect (vs a mutable breaker field threaded through Bridge.t): it
    centralizes the breaker across many read sites with zero plumbing, and makes
    the freshness policy trivially mockable in tests (swap [classify]).

    IMPORTANT: perform {!read_ipc} only in SYNCHRONOUS sections. An effect
    performed across a Jane Street Async bind will not resume — so the live
    Async trader loop must call this inside a synchronous step, not around a
    [Deferred] computation. *)

open! Core

(** Freshness verdict for one IPC read. *)
type freshness =
  | Fresh of Yojson.Safe.t
  | Stale
  | Missing

type _ Stdlib.Effect.t += Read_ipc : string -> Yojson.Safe.t option Stdlib.Effect.t

(** Read an IPC value by key inside a {!with_circuit_breaker} scope. Returns the
    decoded JSON when fresh, or [None] when stale/missing or once the breaker has
    tripped. *)
let read_ipc (key : string) : Yojson.Safe.t option = Stdlib.Effect.perform (Read_ipc key)

(** Run [f] under a staleness circuit-breaker.

    @param max_consecutive trip after this many stale/missing reads in a row.
    @param classify maps an IPC key to its current {!freshness}.
    @param on_trip fired exactly once, the moment the breaker opens. *)
let with_circuit_breaker
      ~(max_consecutive : int)
      ~(classify : string -> freshness)
      ~(on_trip : unit -> unit)
      (f : unit -> 'a)
  : 'a
  =
  let consecutive_stale = ref 0 in
  let tripped = ref false in
  let open Stdlib.Effect.Deep in
  match_with
    f
    ()
    { retc = (fun x -> x)
    ; exnc = (fun e -> raise e)
    ; effc =
        (fun (type c) (eff : c Stdlib.Effect.t) ->
          match eff with
          | Read_ipc key ->
            Some
              (fun (k : (c, _) continuation) ->
                if !tripped
                then continue k None
                else (
                  match classify key with
                  | Fresh j ->
                    consecutive_stale := 0;
                    continue k (Some j)
                  | Stale | Missing ->
                    Int.incr consecutive_stale;
                    if !consecutive_stale >= max_consecutive
                    then (
                      tripped := true;
                      on_trip ());
                    continue k None))
          | _ -> None)
    }

(** Real freshness classifier: a key is [Missing] if its file is absent,
    [Stale] if its mtime is older than [max_age_s], else [Fresh] of its parsed
    JSON. [now] is injectable for deterministic tests. *)
let classify_mtime ~(now : float) ~(max_age_s : float) ~(path_of : string -> string)
  : string -> freshness
  =
  fun key ->
  let path = path_of key in
  match Core_unix.stat path with
  | exception _ -> Missing
  | stat ->
    let age = now -. stat.st_mtime in
    if Float.(age > max_age_s)
    then Stale
    else (
      match Or_error.try_with (fun () -> Yojson.Safe.from_file path) with
      | Ok j -> Fresh j
      | Error _ -> Missing)
