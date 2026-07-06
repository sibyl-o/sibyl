open! Core

type st = Closed | Open | Half_open

type t =
  { mutable st : st
  ; mutable consecutive_failures : int
  ; mutable opened_at : Time_ns.t
  ; max_consecutive_failures : int
  ; cooldown : Time_ns.Span.t
  }

let create ?(max_consecutive_failures = 3) ?(cooldown_s = 30.0) () =
  { st = Closed
  ; consecutive_failures = 0
  ; opened_at = Time_ns.epoch
  ; max_consecutive_failures
  ; cooldown = Time_ns.Span.of_sec cooldown_s
  }

let before_request t ~now =
  match t.st with
  | Closed | Half_open -> `Allow
  | Open ->
    if Time_ns.( >= ) now (Time_ns.add t.opened_at t.cooldown)
    then ( t.st <- Half_open; `Allow )
    else `Reject "circuit open"

let record_success t =
  t.st <- Closed;
  t.consecutive_failures <- 0

let record_failure t ~now =
  t.consecutive_failures <- t.consecutive_failures + 1;
  match t.st with
  | Half_open -> t.st <- Open; t.opened_at <- now
  | Open -> ()   (* already open; cooldown proceeds on schedule, don't extend it *)
  | Closed ->
    if t.consecutive_failures >= t.max_consecutive_failures
    then ( t.st <- Open; t.opened_at <- now )

let state t = match t.st with
  | Closed -> `Closed | Open -> `Open | Half_open -> `Half_open
