(** Startup consistency verdict for the flatten-on-shutdown CSP wheel: a
    non-empty position set at startup is unaccounted (the wheel ignores
    exchange positions), unless overridden. *)

open! Core

val position_verdict : n_positions:int -> allow_override:bool -> [ `Ok | `Trip of string ]

(** Asset-class-scoped [position_verdict] for the shared-account Alpaca CSP
    wheel: drops ONLY positions explicitly labelled "us_equity" (the equities
    sleeve's holdings), counting a "us_option" and a [None]/unknown asset_class
    as unaccounted (fail-closed). See the implementation for the full rationale. *)
val startup_verdict :
  asset_classes:string option list -> allow_override:bool -> [ `Ok | `Trip of string ]
