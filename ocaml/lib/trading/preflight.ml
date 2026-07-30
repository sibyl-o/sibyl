(** Startup consistency verdict for the flatten-on-shutdown CSP wheel — see
    preflight.mli. *)

open! Core

let position_verdict ~n_positions ~allow_override : [ `Ok | `Trip of string ] =
  if n_positions <= 0 || allow_override then `Ok
  else `Trip (sprintf "pre-flight: %d unaccounted startup positions" n_positions)

(** Is [ac] a broker asset_class this engine must ACCOUNT FOR at startup?
    Everything except an explicit "us_equity" (the Python equities sleeve's
    holdings on the shared Alpaca account). A [None]/unknown class counts —
    fail-closed toward TRIPPING, since an unclassifiable position is exactly
    what we must not trade over. *)
let manages_asset_class (ac : string option) : bool =
  not (Option.equal String.equal ac (Some "us_equity"))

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
let flattenable_asset_class (ac : string option) : bool =
  Option.equal String.equal ac (Some "us_option")

(** Asset-class-scoped [position_verdict] for the Alpaca CSP wheel, which runs
    on a SHARED paper account alongside the equities sleeve. The equities sleeve
    labels its holdings "us_equity"; the wheel only manages options ("us_option").
    So the equities sleeve's stock is NOT the wheel's to account for — counting
    it here halts the wheel on another sleeve's shares (availability bug), and
    adopting it under an override would write covered calls against shares the
    wheel doesn't own (safety bug).

    Policy: drop ONLY positions explicitly labelled "us_equity". A "us_option"
    still counts (trips), and — deliberately — a [None]/unknown asset_class ALSO
    still counts (fail-CLOSED: never trade blind on a position we cannot
    classify). Excluding only the explicit label, rather than including only
    "us_option", is what makes an unclassifiable position keep tripping.

    [asset_classes] is the broker-native asset_class of each startup position
    ([None] when the field is absent). Delegates to [position_verdict] with the
    FILTERED count, so the trip message format is unchanged. *)
let startup_verdict ~asset_classes ~allow_override : [ `Ok | `Trip of string ] =
  let n_unaccounted = List.count asset_classes ~f:manages_asset_class in
  position_verdict ~n_positions:n_unaccounted ~allow_override
