(** Startup consistency verdict for the flatten-on-shutdown CSP wheel: a
    non-empty position set at startup is unaccounted (the wheel ignores
    exchange positions), unless overridden. *)

open! Core

val position_verdict : n_positions:int -> allow_override:bool -> [ `Ok | `Trip of string ]

(** Is [ac] a broker asset_class this engine must ACCOUNT FOR at startup?
    Everything except an explicit "us_equity" (the Python equities sleeve's
    holdings on the shared Alpaca account). A [None]/unknown class counts —
    fail-closed toward TRIPPING, since an unclassifiable position is exactly
    what we must not trade over. *)
val manages_asset_class : string option -> bool

(** Is [ac] a broker asset_class this engine may CLOSE during the
    shutdown flatten? Strict allowlist: only "us_option".

    The asymmetry with [manages_asset_class] is deliberate, not drift. Both
    fail closed, but "closed" means the opposite default for a GUARD versus an
    ACTUATOR: an unknown class must TRIP the startup guard (act) and must NOT
    be liquidated by the flatten (don't act). Sharing one predicate would make
    the flatten sell an unknown- or "crypto"-class position that is not ours —
    the 2026-07-29 incident (issue #1545) in a new asset class.

    Invariant, enforced by test: flattenable => managed. The flatten can never
    touch anything the startup guard considers not-ours. *)
val flattenable_asset_class : string option -> bool

(** Asset-class-scoped [position_verdict] for the shared-account Alpaca CSP
    wheel: drops ONLY positions explicitly labelled "us_equity" (the equities
    sleeve's holdings), counting a "us_option" and a [None]/unknown asset_class
    as unaccounted (fail-closed). See the implementation for the full rationale. *)
val startup_verdict :
  asset_classes:string option list -> allow_override:bool -> [ `Ok | `Trip of string ]
