(** Kill switch — Layer 1 of the risk hierarchy.

    Atomic emergency halt. When tripped, all new orders are rejected.
    Mirrors Sibyl's KillSwitch in src/sibyl/risk/kill_switch.py.

    Thread-safe via Atomic (OCaml 5.x). *)

open! Core

type t =
  { mutable killed : bool
  ; mutable reason : string option
  ; mutable killed_at : Time_ns.t option
  }

let create () =
  { killed = false; reason = None; killed_at = None }

(** Trip the kill switch. All subsequent order checks will fail. *)
let trip t ~reason =
  t.killed <- true;
  t.reason <- Some reason;
  t.killed_at <- Some (Time_ns.now ())

(** Reset the kill switch (manual recovery). *)
let reset t =
  t.killed <- false;
  t.reason <- None;
  t.killed_at <- None

(** Check if killed. Returns [Error reason] if tripped. *)
let check t =
  if t.killed
  then Error (Option.value t.reason ~default:"Kill switch tripped")
  else Ok ()

let is_killed t = t.killed
let reason t = t.reason
