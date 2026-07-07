(** Startup consistency verdict for the flatten-on-shutdown CSP wheel: a
    non-empty position set at startup is unaccounted (the wheel ignores
    exchange positions), unless overridden. *)

open! Core

val position_verdict : n_positions:int -> allow_override:bool -> [ `Ok | `Trip of string ]
