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

(** One operator-facing line for one startup broker row: instrument, asset
    class, absolute quantity, side (from the quantity's sign) and whether
    [manages_asset_class] counts it. A row whose instrument did not parse is
    shown, and counted, without a symbol. *)
val startup_position_line :
  Sibyl_contract.Instrument.position option * string option -> string

(** Asset-class-scoped [position_verdict] for the shared-account Alpaca CSP
    wheel: drops ONLY positions explicitly labelled "us_equity" (the equities
    sleeve's holdings), counting a "us_option" and a [None]/unknown asset_class
    as unaccounted (fail-closed). See the implementation for the full rationale. *)
val startup_verdict :
  asset_classes:string option list -> allow_override:bool -> [ `Ok | `Trip of string ]

(** Does [reason] have the exact SHAPE [position_verdict] mints — the trip
    message's two bracketing literals around a count that round-trips through
    [Int.to_string] and is at least 1?

    Shape, not provenance: [Kill_switch.trip] accepts an arbitrary string, so
    no predicate over display text can prove which code wrote a persisted
    reason. It is safe anyway because shape is only one conjunct of
    [stale_latch_decision] — see there. *)
val is_startup_position_trip : string -> bool

(** Build the startup position evidence from the broker read.

    The argument is the LOSSLESS row shape — one entry per row the broker
    returned, its first component [None] when the instrument did not parse — so
    the engine's fail-open list (already-parsed rows, [] on a failed read) is a
    type error here. The type stops that substitution; it cannot stop a
    deliberate [Error _ -> Ok []] coercion, since no type distinguishes two
    empty lists. Prefer [startup_views], which leaves the caller nothing to
    derive. *)
val evidence_of_position_rows :
  (('a option * string option) list, string) Result.t
  -> [ `Verified of string option list | `Unavailable of string ]

(** Both views of ONE startup broker read: the fail-open TRADING list (parsed
    rows only, [] on a failed read) and the GUARD evidence.

    Returned as a pair so the engine has a single binding and nothing to
    re-derive. Deriving them separately is how a broker outage could be made to
    look like a verified-empty account — #1848 inverted. *)
val startup_views :
  (('a option * string option) list, string) Result.t
  -> ('a * string option) list
     * [ `Verified of string option list | `Unavailable of string ]

(** Should a kill-switch trip RESTORED from the checkpoint be cleared at
    startup?

    The bug this ends (issue #1848, and the unbuilt item 5 of #1545): the
    startup pre-flight could only ever TRIP, never clear, and the trip is
    persisted in the checkpoint and restored on the next boot. So the latch
    outlived its own cause. Measured on gmk: dx-paper tripped on 2026-08-01
    with 2 unaccounted AAPL puts; an operator bought both back and they filled
    on 2026-08-03; the Alpaca account has reported 0 positions ever since; and
    the engine still restored that trip on every one of its next 8 restarts
    and placed 0 orders for 42 days. Every one of those startups computed a
    fresh verdict of [`Ok] and threw it away.

    A latch that cannot clear is a dead book. A latch that clears itself on an
    unchecked condition is worse, so clearing requires POSITIVE PROOF and
    nothing less:

    - there is a restored trip to clear;
    - [is_startup_position_trip] says this module minted its reason (a
      drawdown, daily-loss or consecutive-error trip is never touched — only
      the tripper may clear its own latch);
    - the startup broker read SUCCEEDED — hence [positions] carries evidence
      rather than a list, because the caller's fail-open coercion of a failed
      read to [] must not be able to masquerade as an empty account;
    - the verdict on that read, with [allow_override:false] hard-wired
      internally, is [`Ok].

    Any one of those failing yields [`Hold reason] and the latch stands. *)
val stale_latch_decision :
  restored_reason:string option
  -> positions:[ `Verified of string option list | `Unavailable of string ]
  -> [ `Clear of string | `Hold of string ]

(** Apply the whole startup pre-flight to [kill_switch] and return the
    operator-facing lines, in order, for the caller to print.

    Sequence: read the restored trip (before anything can change it), report a
    failed broker read, trip on this boot's verdict, then decide the restored
    latch. The engine's startup used to sequence these itself, which left the
    sequencing untested. One constraint is load-bearing — the restored reason
    must be read before any trip; the trip/clear block order is presentation
    only. See the implementation.

    A failed read still contributes an empty class list to the TRIP verdict
    (fail-open, unchanged: the transport already retried, and a venue that
    cannot be read cannot be traded). It can never justify a CLEAR. *)
val apply_startup_latch :
  kill_switch:Sibyl_risk.Kill_switch.t
  -> positions:[ `Verified of string option list | `Unavailable of string ]
  -> allow_override:bool
  -> string list
