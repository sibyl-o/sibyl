(** Startup consistency verdict for the flatten-on-shutdown CSP wheel — see
    preflight.mli. *)

open! Core

(* The trip message is split into the two literals that bracket its only
   variable part (the count), because it is READ BACK as well as written: a
   restored latch may only be cleared when THIS module minted its reason
   (see [is_startup_position_trip]). Minting and recognising from one pair of
   constants is what stops the two halves drifting apart — a reworded message
   with a hand-written matcher elsewhere would silently make every latch
   permanent again. Pinned by a round-trip test over the count. *)
let startup_trip_prefix = "pre-flight: "
let startup_trip_suffix = " unaccounted startup positions"

let position_verdict ~n_positions ~allow_override : [ `Ok | `Trip of string ] =
  if n_positions <= 0 || allow_override then `Ok
  else
    `Trip
      (sprintf "%s%d%s" startup_trip_prefix n_positions startup_trip_suffix)

(** Was [reason] minted by [position_verdict]? Exact shape only: the two
    bracketing literals with a non-empty run of DIGITS between them.

    Deliberately stricter than a prefix test. This predicate is the sole gate
    on clearing a persisted kill-switch trip, so anything it accepts becomes
    auto-clearable; a loose match would let an unrelated halt that merely
    starts with "pre-flight: " be erased by a clean position read. *)
let is_startup_position_trip (reason : string) : bool =
  let plen = String.length startup_trip_prefix in
  let slen = String.length startup_trip_suffix in
  (* STRICTLY greater: the two literals must not overlap, and the count
     between them must be at least one character. Both matter — the prefix
     ends with the same space the suffix begins with, so
     "pre-flight: unaccounted startup positions" (no count, 41 chars)
     satisfies both [is_prefix] and [is_suffix] on a 12+30 = 42-char budget.
     Without this length guard the slice below would be handed a negative
     length and raise. *)
  String.length reason > plen + slen
  && String.is_prefix reason ~prefix:startup_trip_prefix
  && String.is_suffix reason ~suffix:startup_trip_suffix
  && (let count =
        String.sub reason ~pos:plen ~len:(String.length reason - plen - slen)
      in
      String.for_all count ~f:Char.is_digit)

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

(** Should a kill-switch trip RESTORED from the checkpoint be cleared at
    startup? See preflight.mli for the full rationale and the 2026-08-01
    incident this exists to end.

    [positions] is the startup broker read, which must arrive as evidence and
    not as a list: [`Unavailable] (the read failed) and [`Verified []] (the
    read succeeded and the account is empty) are different facts, and only the
    second is proof of anything. The caller's existing fail-open coercion of a
    failed read to [] must never be able to reach this function.

    Four things must all hold to clear, and each one is a separate [`Hold]:
    there is a restored trip; THIS module minted its reason; the position read
    succeeded; and the fresh verdict on that read is [`Ok].

    [allow_override:false] is hard-wired, so the
    SIBYL_DX_ALLOW_STARTUP_POSITIONS escape hatch CANNOT reach the clear path.
    That hatch means "trade on top of these positions anyway" — an operator
    assertion, not evidence the account is clean. Threading it through would
    make the latch clearable by the very flag used when the latch's own
    condition is still true. Clearing is gated on proof only. *)
let stale_latch_decision ~restored_reason ~positions
  : [ `Clear of string | `Hold of string ] =
  match restored_reason with
  | None -> `Hold "no restored kill-switch trip"
  | Some reason ->
    if not (is_startup_position_trip reason) then
      `Hold
        (sprintf
           "restored trip is not a pre-flight startup-position trip (%s) — \
            only the tripper may clear its own latch"
           reason)
    else (
      match positions with
      | `Unavailable err ->
        `Hold
          (sprintf
             "startup position read FAILED (%s) — cannot prove the account is \
              clean, so the latch stands"
             err)
      | `Verified asset_classes ->
        (match startup_verdict ~asset_classes ~allow_override:false with
         | `Ok -> `Clear reason
         | `Trip still -> `Hold (sprintf "still unaccounted (%s)" still)))

(** The whole startup pre-flight sequence, applied to [kill_switch]. Returns
    the operator-facing lines in order; the caller only prints them.

    This lives here, rather than inline in the engine's startup, so the path
    can actually be driven by a test. The previous arrangement — the policy in
    a library, the sequencing in [bin/main.ml] — left the ordering and the
    argument wiring untested, and the ordering is load-bearing: the restored
    reason must be read BEFORE any trip (or this boot's own trip looks
    inherited), and the clear must run AFTER it (or a boot that finds fresh
    positions is decided on the previous boot's evidence).

    Note which value reaches [stale_latch_decision]: [positions] itself, never
    a list derived from it. A failed read still contributes an EMPTY class list
    to the trip verdict — unchanged fail-open behaviour, because the transport
    already retried and a venue that cannot be read cannot be traded — but that
    same emptiness must never be readable as "the account is clean". Passing
    the evidence through whole is what keeps those two uses apart. *)
let apply_startup_latch ~kill_switch ~positions ~allow_override : string list =
  (* Read the RESTORED trip first: after the trip below, a latch this boot set
     is indistinguishable from one it inherited. *)
  let restored_reason =
    if Sibyl_risk.Kill_switch.is_killed kill_switch
    then Sibyl_risk.Kill_switch.reason kill_switch
    else None
  in
  let read_lines =
    match positions with
    | `Verified _ -> []
    | `Unavailable err ->
      [ sprintf
          "position read FAILED (%s) — startup guard fails OPEN this boot; a \
           restored latch cannot be cleared"
          err
      ]
  in
  let asset_classes =
    match positions with `Verified acs -> acs | `Unavailable _ -> []
  in
  let trip_lines =
    match startup_verdict ~asset_classes ~allow_override with
    | `Ok -> []
    | `Trip reason ->
      Sibyl_risk.Kill_switch.trip kill_switch ~reason;
      [ sprintf
          "HALTED — %s (set SIBYL_DX_ALLOW_STARTUP_POSITIONS=1 to override)"
          reason
      ]
  in
  let latch_lines =
    match stale_latch_decision ~restored_reason ~positions with
    | `Clear reason ->
      Sibyl_risk.Kill_switch.reset kill_switch;
      [ sprintf
          "latch CLEARED — %S no longer holds (broker read verified, 0 \
           unaccounted positions)"
          reason
      ]
    | `Hold why ->
      (* Only narrate a latch this boot INHERITED; a fresh trip has already
         printed its own HALTED line. *)
      (match restored_reason with
       | Some _ -> [ sprintf "latch HELD — %s" why ]
       | None -> [])
  in
  read_lines @ trip_lines @ latch_lines
