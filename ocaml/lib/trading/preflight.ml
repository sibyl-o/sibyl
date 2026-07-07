(** Startup consistency verdict for the flatten-on-shutdown CSP wheel — see
    preflight.mli. *)

open! Core

let position_verdict ~n_positions ~allow_override : [ `Ok | `Trip of string ] =
  if n_positions <= 0 || allow_override then `Ok
  else `Trip (sprintf "pre-flight: %d unaccounted startup positions" n_positions)
