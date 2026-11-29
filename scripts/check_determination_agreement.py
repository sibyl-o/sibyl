#!/usr/bin/env python3
"""Does our scored outcome agree with the VENUE's own determination? (ADR-031 §1.1)

The reader half of the first reality-contact instrument. It compares
``alpha_event_ledger.outcome`` — what our settler decided and what every scoreboard
is computed from — against ``venue_determination.venue_result``, the venue's own
settled YES/NO transcribed verbatim by a decode path that shares no code with the
settle path (``src/sibyl/reality/``).

It deliberately does NOT compare ``strike_type`` / ``floor_strike`` / ``cap_strike``
/ ``rules_primary``. Those are contract SPEC — a precondition that we read the
contract correctly — and a check built on them goes green the moment our parser
copies a field off the wire, which is a parser-regression test wearing the label of
an identity check.

    usage:
        uv run python scripts/check_determination_agreement.py
        uv run python scripts/check_determination_agreement.py --domain weather \\
            --since-hours 720 --json /tmp/determination_agreement.json

    exit codes:
        0  PASS          every settled row carries a usable determination, none
                         disagree, and BOTH arms of the contrast were sampled
        2  FAIL          a disagreement, a settled row with no usable
                         determination, an unreadable verdict, or two captures of
                         one market that contradict each other
        3  INSUFFICIENT  nothing to compare, only one arm of the contrast sampled,
                         the newest USABLE capture is stale, the newest COMPARED
                         settlement is stale (a dead settler reads green over old
                         agreeing rows), or capture age could not be measured at all
        1  (reserved)    the script itself failed — never a verdict

THE FOUR PROPERTIES THAT MAKE THIS MORE THAN A GREEN LIGHT
----------------------------------------------------------

**Coverage is part of the result, and there is no inner join.** The denominator is
every settled non-backtest ledger row for the domain in the window. Determinations
are then looked up per contract and a miss is a FAILURE, not an excluded row. This
is the death ADR-031 predicts for the whole mechanism: fetches start failing
intermittently, failures become absent rows, an inner join silently narrows to what
happened to succeed, and the report says ``mismatches: 0`` forever over a
survivorship-biased subset. The join is written as a dictionary lookup with an
explicit "absent" branch precisely so that narrowing cannot be expressed.

**Three states, never two.** An empty sample, a one-armed sample, a stale capture
path, a stale SETTLE path and an unmeasurable capture age are all INSUFFICIENT. A
check that returns green on those converts "unknown" into "verified", which is what
34,000 passing tests did. Two of those five exist because a review of this file
constructed the green run they permit: freshness measured over failed captures lets
a heartbeat of errors certify a dead decode path, and a settler that stops resolving
anything leaves old rows agreeing with their old determinations forever.

**The disagreement region is reported, not assumed.** A home/away transposition
disagrees on nearly every settlement; a wrong station with correlated readings
disagrees almost never. So a green run means nothing until settlements have fallen
where the two interpretations diverge. This check reports, per named hypothesis,
how many settlements could have exposed it — and reports honestly that the
boundary-shaped hypotheses (wrong station, near-strike geometry, wrong vintage) are
UNSAMPLED by construction, because exposing them needs the venue's own OBSERVATION
and this venue does not publish one (see "The observation gap" below).

**Read-only, and it sees quarantined rows.** No ``AND NOT COALESCE(quarantined,
FALSE)`` anywhere in this file. A check that hides flagged rows from itself goes
green by erasing its own evidence over a history that is still poisoned;
quarantined rows are compared like any other and counted separately in the output.
Quarantine stays an operator action taken on what this check reports.

THE OBSERVATION GAP — WHAT THIS CHECK CANNOT DO
-----------------------------------------------
ADR-031 asks the independent realize leg for three things: the venue's
**determination**, the supporting **official observation**, and the applicable
**vintage**. Kalshi supplies the first and only the first.

The temperature behind a weather settlement comes from The Weather Company (the
venue's ``rules_primary`` names it, along with the station — e.g. ``CLIMDW`` for
Chicago), a source we do not hold; and weather has no release vintage. There is
therefore no observation column to read, and deliberately none was created: a
column named "observation" holding an NWS value WE fetched would be our own number
wearing the venue's label, which is the exact substitution ADR-031 §1.0 exists to
forbid.

Two consequences, both load-bearing:

1. **CRPS cannot be validated by this check.** CRPS scores a distribution against a
   realized scalar. This instrument sees only a binary verdict, so it can establish
   that our YES/NO agrees with the venue's while the scalar we scored the
   distribution against is a different number from a different station. Outcome
   agreement is necessary and nowhere near sufficient for the CRPS ledger.
2. **The near-boundary hypotheses stay unsampled however long this runs.** Whether
   a settlement fell close enough to the strike for a wrong station or an
   off-by-one geometry to flip it is a question about the observed value. Without
   it the size of that disagreement region is not merely small — it is not
   computable, and the report says so rather than reporting zero.

What would close it: an assertion against the settlement source itself — The
Weather Company's own observation for the station the venue names — which is a
different anchor from anything ADR-031 currently specifies and is not designed.
Recorded as an open gap in ADR-031 and in ``src/sibyl/reality/README.md``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

# The settle reasons that mean "copied from the venue". A MIRROR of
# `determination_store.INHERITED_SETTLE_REASONS`, pinned equal by a test: this reader
# may import nothing from `sibyl.reality` (the path whose work it checks — ADR-031
# independence, `test_the_reader_imports_nothing_that_decides_a_settlement`). #2325
# added the second reason; a copied row stamped with it is still not an independent
# derivation.
INHERITED_SETTLE_REASONS = frozenset({"venue_determination", "venue_determined_unfinalized"})

# gmk pulled #2313 at this instant; from then on the weather settler only COPIES the
# venue's verdict. A weather row settled AFTER it with `settle_reason` NULL is a copy
# the position path did not label (#2349): it is compared below as a verdict our
# settler DERIVED, i.e. an AGREE the venue gave itself. It is COUNTED and WARNED, never
# a verdict state: such rows are a known, provable set (a backfill labels them), and
# the NULL rows BEFORE this instant are genuine NWS-derived verdicts this check exists
# to compare.
UNLABELLED_COPY_EPOCH = datetime(2026, 9, 23, 23, 53, tzinfo=UTC)


def _settled_after_epoch(value: Any) -> bool:
    """True only for a datetime settled strictly after `UNLABELLED_COPY_EPOCH`.

    A NAIVE datetime is read as UTC (the column is UTC; comparing naive with aware would
    raise and take the whole check with it). Anything that is not a datetime (a string,
    None) cannot be placed and is not counted.
    """
    if not isinstance(value, datetime):
        return False
    return (value if value.tzinfo else value.replace(tzinfo=UTC)) > UNLABELLED_COPY_EPOCH


EXIT_PASS = 0
EXIT_SCRIPT_ERROR = 1
EXIT_FAIL = 2
EXIT_INSUFFICIENT = 3

PASS = "PASS"
FAIL = "FAIL"
INSUFFICIENT = "INSUFFICIENT"

_EXIT_FOR_VERDICT = {PASS: EXIT_PASS, FAIL: EXIT_FAIL, INSUFFICIENT: EXIT_INSUFFICIENT}

# The only two strings this check will read as a verdict. Anything else — "void",
# "", a novel value from a venue redesign — is UNREADABLE and fails, because
# guessing what a new value means is how a check starts agreeing with itself.
VENUE_YES = "yes"
VENUE_NO = "no"

# Per-row classifications. Everything that is not AGREE or one of the
# INSUFFICIENT-side states is a failure.
AGREE = "agree"
MISMATCH = "mismatch"
MISSING_NO_CAPTURE = "missing:no_capture"
MISSING_FETCH_ERROR = "missing:fetch_error"
MISSING_UNVERIFIABLE = "missing:unverifiable_attachment"
MISSING_NO_VERDICT = "missing:venue_reported_no_verdict"
UNREADABLE = "unreadable_verdict"
UNSTABLE = "captures_contradict"
OURS_MISSING = "our_outcome_is_null"

#: The row TOOK its outcome from the venue and still holds the verdict its capture
#: shows. Counting it as an agreement would count the venue agreeing with itself, so
#: it is neither an agreement nor a failure: excluded from the comparison. (A row that
#: took its outcome from the venue and does NOT hold that verdict is
#: ``INHERITED_MISMATCH``, below — the copy is checked even though the venue is not.)
#:
#: This exists because the weather settler now settles on ``venue_determination``
#: rather than deriving an outcome (``cli/factory.py::_make_weather_settler``). That is
#: the right thing for the ledger and fatal for this check, which measures whether an
#: INDEPENDENT derivation matches the venue. A faithful copy agrees by construction,
#: so counting it would let this instrument certify itself green on a population where
#: it cannot fail — the same "green by erasing its own evidence" shape the module
#: docstring refuses for quarantined rows, arriving from the opposite direction.
#:
#: Note what happens as the migration completes: the derived population shrinks toward
#: zero and ``compared`` with it, at which point the existing ``compared == 0`` branch
#: reports INSUFFICIENT. That is correct and deliberate. This check's subject is the
#: geometry derivation, and when nothing derives a weather outcome any more there is
#: genuinely nothing here to check — which must read as "no evidence", never as "PASS".
INHERITED = "inherited_from_venue"

#: The row SAYS it inherited the venue's verdict and no usable capture backs that up.
#: A FAILING state, unlike ``INHERITED``: "we took this from the venue" with nothing
#: to point at is an unverifiable provenance claim, and those are exactly what
#: ADR-031 §1.0 exists to refuse — it is also the shape in which a settler bug that
#: stamped the wrong `settle_reason`, or a hand-written correction, would otherwise be
#: invisible to this check.
INHERITED_UNVERIFIABLE = "inherited_but_unverifiable"

#: The row SAYS it inherited the venue's verdict, a usable capture exists, and the
#: row's outcome is the OPPOSITE of it. A copy defect, and a FAILING state.
#:
#: This state did not exist before 2026-09-24, and its absence was a defect in the
#: reasoning above ``INHERITED``: "comparing an inherited row would compare the venue
#: against itself" holds only if the copy was faithful. The comparison tells us
#: nothing about the VENUE — it tells us everything about the COPY. A settler that
#: inverted the verdict, a correction script run against the wrong capture, or any
#: later writer that changed `outcome` without resetting `settle_reason` all produce
#: a row stamped `venue_determination` that disagrees with the venue, and before this
#: state all of them classified ``INHERITED`` and left the check (ADR-026 R2a, panel
#: round 1 on #2317). An inherited row now passes through every test a derived row
#: does — contradicting captures, an unreadable verdict, a NULL outcome — and differs
#: only in what agreement means: it leaves the comparison as ``INHERITED`` rather
#: than counting as an independent ``AGREE``.
INHERITED_MISMATCH = "inherited_but_disagrees"

#: The venue put this market under its OUTCOME REVIEW (#2394, panel R1 G1): a confirmed,
#: error-free capture at status ``disputed`` or ``amended`` (Rule 7.1; ``Market.status``,
#: OpenAPI v3.31.0) with no STRICTLY LATER confirmed, error-free ``finalized`` capture.
#: The venue's word on the market is not final, so the row cannot be certified against
#: it: a FAILING state, classified FIRST, whatever the captures before the review said.
#: Before this state, finalized YES -> disputed read ``agree`` (or
#: ``inherited_from_venue``) and R1 counted the row covered. The chronology is
#: implemented HERE, independently of ``determination_store`` (ADR-031: the instrument
#: does not import the reader it audits).
UNDER_REVIEW = "venue_under_review"
_REVIEW_STATUSES = frozenset({"disputed", "amended"})

#: The venue's outcome review was RELEASED by a later ``finalized`` capture, and none of
#: those later finalized captures is USABLE (a finalized ``''`` or NULL result: #2394 round
#: 2 H1). The committee finalized and said nothing a row can be checked against, so no
#: determination of record exists after the review: a FAILING state, and UNCOVERED for
#: R1 like ``UNDER_REVIEW`` (round 3 R3-REG-1), never the pre-review verdict. Until round
#: 3 it read ``unreadable_verdict``, which R1 counts covered (an unreadable verdict HAS a
#: determination), so a reviewed row passed R1 on the verdict the review set aside.
REVIEW_NO_VERDICT = "venue_review_released_no_verdict"

_FAILING_STATES = frozenset(
    {
        MISMATCH,
        MISSING_NO_CAPTURE,
        MISSING_FETCH_ERROR,
        MISSING_UNVERIFIABLE,
        MISSING_NO_VERDICT,
        UNREADABLE,
        UNSTABLE,
        OURS_MISSING,
        INHERITED_UNVERIFIABLE,
        INHERITED_MISMATCH,
        UNDER_REVIEW,
        REVIEW_NO_VERDICT,
    }
)


@dataclass
class RowVerdict:
    """One settled ledger row versus the venue's determination for its contract."""

    contract_id: str
    prediction_id: str | None
    state: str
    our_outcome: bool | None
    venue_result: str | None
    quarantined: bool
    detail: str | None = None


@dataclass
class AgreementReport:
    """The full result of one run. Every count here is part of the claim."""

    domain: str
    verdict: str = INSUFFICIENT
    reasons: list[str] = field(default_factory=list)

    # Coverage — expected N versus present N-k, per ADR-031.
    expected_rows: int = 0
    present_rows: int = 0  # rows carrying a usable, readable determination
    missing_rows: int = 0
    distinct_contracts: int = 0
    distinct_contracts_with_determination: int = 0
    quarantined_rows: int = 0  # visible and compared, never filtered out

    # Agreement.
    compared: int = 0
    agreements: int = 0
    mismatches: int = 0
    #: Rows excluded from the comparison because they took their outcome from the
    #: venue (see ``INHERITED``). Reported rather than netted away: "we compared 40
    #: rows" and "we compared 40 of 4,000 because the other 3,960 inherited" are very
    #: different claims about how much this run establishes.
    inherited_rows: int = 0
    #: Rows that claim venue provenance and hold the OPPOSITE of the venue's verdict
    #: (``INHERITED_MISMATCH``). They have a usable determination, so they are not
    #: missing evidence; they are a copy defect, and counted as one.
    inherited_mismatches: int = 0
    #: Rows settled on the 24h FALLBACK — a verdict the venue had determined but not
    #: finalized (``venue_determined_unfinalized``, #2326) — in ANY state. Not a failure
    #: in itself; counted so every run shows how often the fallback was used. Counted by
    #: settle reason, not by state (#2326 round 2): a fallback copy the venue later
    #: finalized the other way is an ``INHERITED_MISMATCH`` AND a use of the fallback,
    #: and counting only the faithful copies hid exactly the uses that went wrong.
    inherited_unfinalized: int = 0
    state_counts: dict[str, int] = field(default_factory=dict)
    mismatch_examples: list[dict[str, Any]] = field(default_factory=list)
    #: One worked example per failing state — the operator's first question about
    #: a red run is always "which contract, and why", and a bare count cannot
    #: distinguish a dead capture path from a venue redesign.
    failure_details: dict[str, str] = field(default_factory=dict)

    # Disagreement region — how many settlements could have exposed each shape of
    # bug. A green run over a region of size zero is evidence of nothing.
    region_inversion: int = 0  # our outcome is the venue's complement
    region_always_no: int = 0  # our scorer can only emit NO (needs venue YES)
    region_always_yes: int = 0  # our scorer can only emit YES (needs venue NO)
    region_boundary: str = "UNSAMPLED (no venue observation — see the observation gap)"
    venue_yes: int = 0
    venue_no: int = 0
    ours_yes: int = 0
    ours_no: int = 0

    # Freshness of the capture path itself. Measured over USABLE captures only:
    # a capture path whose every fetch fails still writes rows (deliberately —
    # see the store), and counting those as freshness would let a heartbeat of
    # failures certify a decode path that has not produced a verdict in a month.
    newest_capture_at: datetime | None = None
    capture_age_hours: float | None = None
    determinations_seen: int = 0
    #: How many of those could serve as evidence. The two differ whenever the
    #: capture path is writing failures, which is exactly when the difference
    #: matters — so the report prints both rather than one under a label that
    #: only describes the other.
    usable_determinations_seen: int = 0
    #: True when usable captures exist but none carried a ``fetched_at`` this
    #: check could read. The staleness gate would otherwise disable ITSELF in
    #: silence — the one shape that turns a dead capture path green.
    capture_age_unmeasurable: bool = False

    # Freshness of the SETTLE path. A dead settler leaves old rows in the window
    # that still agree with their old determinations, and without this the run
    # reports PASS while nothing new has been scored for a month.
    newest_settlement_at: datetime | None = None
    settlement_age_hours: float | None = None
    #: The settle-path twin of ``capture_age_unmeasurable``. Rows were compared
    #: and none carried a readable ``settled_at``, so this gate cannot run either.
    #: A second review round pointed out that shipping one gate with a silent-
    #: disable guard and its twin without one is the same hole with a shorter
    #: reach: `_LEDGER_SQL` already requires ``settled_at IS NOT NULL``, so a
    #: compared row whose value is not a datetime is MORE anomalous, not less.
    settlement_age_unmeasurable: bool = False

    # Informational, NOT part of the verdict: markets the venue has settled for
    # which our ledger holds a (non-backtest) row but no settled one in this window;
    # a market we never traded is not counted (``_VENUE_SETTLED_SQL``). In-flight settlements
    # land here legitimately (our sweep simply has not run yet), so failing on it
    # would fire constantly; it is reported because a persistently large value
    # means our settler is not resolving markets the venue has resolved.
    venue_settled_ledger_open: int = 0

    # Informational, NOT part of the verdict (#2393): contracts the venue FINALIZED at a
    # price, a "last fair price" settle (``result='scalar'``), among the usable captures
    # this run read. Counted per CONTRACT, so NOT in ``state_counts``: that is a per-ROW
    # partition of the ledger rows (``r1_classify`` sums it against ``expected_rows`` and
    # FAILs an unknown key), and these cells have no settled row (a record-only row is
    # excluded under ``venue_fractional_settle``, never settled). Broader than the store's
    # ``VenueVerdicts.fractional`` by design: it shows the venue's verdict, whether or not
    # its value parses to a payout.
    venue_settled_scalar: int = 0

    # Informational, NOT part of the verdict (#2349): weather rows in the window settled
    # after `UNLABELLED_COPY_EPOCH` with `settle_reason` NULL. Each is a venue copy
    # compared as a derived verdict; the run WARNS when this is above zero.
    unlabelled_copies_after_epoch: int = 0

    def to_dict(self) -> dict[str, Any]:
        skip = {"newest_capture_at", "newest_settlement_at", "mismatch_examples"}
        out = {k: v for k, v in self.__dict__.items() if k not in skip}
        out["newest_capture_at"] = (
            self.newest_capture_at.isoformat() if self.newest_capture_at else None
        )
        out["newest_settlement_at"] = (
            self.newest_settlement_at.isoformat() if self.newest_settlement_at else None
        )
        out["mismatch_examples"] = self.mismatch_examples
        return out


def _finalized_scalar_contracts(determinations: list[dict[str, Any]]) -> set[str]:
    """Contracts with a usable capture the venue FINALIZED at a price, a "last fair price"
    settle (``result='scalar'``, #2393). Read by the one rule for a status or a result
    (``_status`` / ``_result``)."""
    return {
        str(d.get("requested_ticker") or "")
        for d in determinations
        if _usable(d) and _result(d) == "scalar" and _status(d) == "finalized"
    } - {""}


def _usable(determination: dict[str, Any]) -> bool:
    """A capture that can serve as evidence about the contract we asked about.

    Clean fetch, attachment confirmed (the venue echoed back byte-identically the
    identifier we asked with), and a non-empty ``result``. An unsettled market's
    ``result`` is the empty string, which is a real answer — "no verdict yet" —
    and not a usable one.
    """
    return (
        determination.get("fetch_error") is None
        and determination.get("attachment") == "confirmed"
        and bool(determination.get("venue_result"))
    )


def _status(determination: dict[str, Any]) -> str:
    # ONE rule for every status this check reads (#2394 round 3 low): `lower()` and
    # nothing else, as the store's SQL reads it (`lower(d.venue_status)`): a padded
    # status is not a review, or a finalization, there, so it is not one here.
    return str(determination.get("venue_status") or "").lower()


def _result(determination: dict[str, Any]) -> str:
    # The same rule for a result the store matches by value (`lower(d.venue_result) =
    # 'scalar'`).
    return str(determination.get("venue_result") or "").lower()


def _review(determinations: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """``(state, detail)`` for the venue's outcome review, or ``(None, None)``.

    Only a confirmed, error-free capture is the venue's word on THIS market: a failed
    fetch or another market's answer neither opens a review nor releases one.
    - OPEN (``UNDER_REVIEW``): no finalized capture fetched STRICTLY later than the
      latest review capture (an equal instant is not later; a later ``determined`` one
      does not release). A finalized capture whose ``fetched_at`` is not a datetime
      cannot be ordered, so it cannot release; a review capture of unreadable time keeps
      the market under review (fail closed).
    - RELEASED, BUT NOT BY A VERDICT (``REVIEW_NO_VERDICT``, #2394 round 2 H1, named
      apart in round 3): a later finalized capture exists, and none of them is USABLE (a
      finalized ``''`` or NULL). The committee finalized and said nothing a row can be
      checked against. So the pre-review verdict is never certified (the store reads it
      ``unreadable``, step 3 of ``VenueVerdicts``' order), and R1 counts the row
      uncovered. Only a later USABLE finalized capture lets the ordinary
      classification run, over ALL the usable finalized captures: finalized YES ->
      review -> finalized NO then reads ``captures_contradict``.
    """
    confirmed = [
        d
        for d in determinations
        if d.get("fetch_error") is None and d.get("attachment") == "confirmed"
    ]
    reviews = [d for d in confirmed if _status(d) in _REVIEW_STATUSES]
    if not reviews:
        return None, None
    review_times = [d.get("fetched_at") for d in reviews]
    if not all(isinstance(t, datetime) for t in review_times):
        return UNDER_REVIEW, "a capture at an outcome-review status has no readable fetched_at"
    last_review = max(t for t in review_times if isinstance(t, datetime))

    def _later_finalized(d: dict[str, Any]) -> bool:
        t = d.get("fetched_at")
        return _status(d) == "finalized" and isinstance(t, datetime) and t > last_review

    statuses = ", ".join(sorted({_status(d) for d in reviews}))
    if not any(_later_finalized(d) for d in confirmed):
        return UNDER_REVIEW, (
            f"the venue's outcome review ({statuses}, latest at {last_review.isoformat()}) "
            "has no later finalized capture"
        )
    if not any(_later_finalized(d) and _usable(d) for d in confirmed):
        return REVIEW_NO_VERDICT, (
            f"the venue's outcome review ({statuses}, latest at {last_review.isoformat()}) "
            "was finalized with no usable result, so no verdict exists after it"
        )
    return None, None


def _classify(
    row: dict[str, Any], determinations: list[dict[str, Any]]
) -> tuple[str, str | None, str | None]:
    """``(state, venue_result, detail)`` for one settled ledger row.

    ``determinations`` is every capture for this contract — possibly empty. The
    empty case is a FAILING state, never a skip: that single choice is what stops
    this check degrading into the inner join ADR-031 predicts.

    A row that took its outcome FROM the venue is judged on its COPY, not as an
    independent derivation. It must SHOW the capture it inherited from (else
    ``INHERITED_UNVERIFIABLE``), pass every test a derived row passes — one
    uncontradicted, readable verdict and a non-NULL outcome — and hold that verdict
    (else ``INHERITED_MISMATCH``). Only then does it leave the comparison as
    ``INHERITED``, rather than counting as an ``AGREE`` the venue gave itself.

    A market under the venue's outcome review is ``UNDER_REVIEW`` before any of that
    (#2394): there is no final verdict yet to compare or copy. One the review released
    with no usable finalized capture after it is ``REVIEW_NO_VERDICT``, never its
    pre-review verdict (round 2 H1, round 3).
    """
    review_state, review_detail = _review(determinations)
    if review_state is not None:
        return review_state, None, review_detail

    inherited = str(row.get("settle_reason") or "") in INHERITED_SETTLE_REASONS
    if inherited and not any(_usable(d) for d in determinations):
        return (
            INHERITED_UNVERIFIABLE,
            None,
            "the row says it took its outcome from the venue, but no usable "
            "determination exists to have taken it from",
        )
    if not determinations:
        return MISSING_NO_CAPTURE, None, "no capture attempt exists for this contract"

    usable = [d for d in determinations if _usable(d)]
    if not usable:
        # Name WHY it is missing — the three causes need different operator
        # responses, and collapsing them to "missing" hides a dead capture path.
        if any(d.get("fetch_error") is not None for d in determinations):
            errors = sorted(
                {str(d.get("fetch_error")) for d in determinations if d.get("fetch_error")}
            )
            return MISSING_FETCH_ERROR, None, f"every capture failed: {'; '.join(errors[:3])}"
        if any(d.get("attachment") != "confirmed" for d in determinations):
            return (
                MISSING_UNVERIFIABLE,
                None,
                "the venue did not echo back the identifier we asked about",
            )
        return (
            MISSING_NO_VERDICT,
            None,
            "we recorded this as settled; every capture shows the venue had not",
        )

    # FINALIZED CAPTURES ARE AUTHORITATIVE (#2325), exactly as `venue_verdicts` reads
    # them for the settler: once the venue has finalized a market, an earlier
    # `determined` capture that differs is the venue's own restatement, not a
    # contradiction. Only finalized captures that disagree with EACH OTHER are.
    def _with_status(status: str) -> list[dict[str, Any]]:
        return [d for d in usable if _status(d) == status]

    final, determined = _with_status("finalized"), _with_status("determined")
    if final:
        usable = final
    elif determined:
        usable = determined
    else:
        # The settler withholds a verdict whose captures are neither finalized nor
        # determined (a NULL or unexpected status); read it the same way here.
        statuses = sorted({str(d.get("venue_status")) for d in usable})
        return (
            UNREADABLE,
            None,
            f"no usable capture is finalized or determined (venue_status {statuses})",
        )

    verdicts = sorted({str(d.get("venue_result")) for d in usable})
    if len(verdicts) > 1:
        return UNSTABLE, None, f"captures disagree: {verdicts}"

    verdict = verdicts[0]
    if verdict not in (VENUE_YES, VENUE_NO):
        return UNREADABLE, verdict, f"venue result {verdict!r} is neither 'yes' nor 'no'"

    ours = row.get("outcome")
    if ours is None:
        return OURS_MISSING, verdict, "settled_at is set but outcome is NULL"

    venue_bool = verdict == VENUE_YES
    if inherited:
        if bool(ours) != venue_bool:
            return (
                INHERITED_MISMATCH,
                verdict,
                f"the row says it copied the venue's verdict, but holds {bool(ours)} "
                f"where the venue settled {verdict!r}",
            )
        return (
            INHERITED,
            None,
            "settled from the venue's own determination and still holds it; there is "
            "no independent derivation here to compare against it",
        )
    if bool(ours) != venue_bool:
        return MISMATCH, verdict, f"we scored {bool(ours)}; the venue settled {verdict!r}"
    return AGREE, verdict, None


def evaluate_agreement(
    ledger_rows: list[dict[str, Any]],
    determinations: list[dict[str, Any]],
    *,
    domain: str,
    now: datetime,
    min_arm: int = 1,
    max_capture_age_hours: float = 48.0,
    max_settlement_age_hours: float = 48.0,
) -> AgreementReport:
    """Compare, count coverage and the disagreement region, and return a verdict.

    Pure: no I/O, no clock, no DB. ``ledger_rows`` is the DENOMINATOR — every
    settled non-backtest row for the domain in the window, INCLUDING quarantined
    ones. ``determinations`` is every capture whose ``requested_ticker`` appears in
    those rows, plus (harmlessly) any others; nothing here filters the denominator
    by what the determinations happen to cover.
    """
    report = AgreementReport(domain=domain)
    report.determinations_seen = len(determinations)
    # #2349 tripwire. Counted here, read by nothing below: the verdict never sees it.
    if domain == "weather":
        report.unlabelled_copies_after_epoch = sum(
            1
            for row in ledger_rows
            if not row.get("settle_reason") and _settled_after_epoch(row.get("settled_at"))
        )

    # Group captures by the key we asked the venue with. This is the JOIN, and it
    # is a lookup with an explicit miss branch, not an inner join: a contract with
    # no entry reaches `_classify` and fails there.
    by_ticker: dict[str, list[dict[str, Any]]] = {}
    for det in determinations:
        ticker = str(det.get("requested_ticker") or "")
        if ticker:
            by_ticker.setdefault(ticker, []).append(det)

    # Freshness over USABLE captures only. A capture path whose every fetch
    # fails still appends rows — that is deliberate, so attrition is visible —
    # but counting those rows as freshness would let a heartbeat of failures
    # certify a decode path that has produced no verdict in a month.
    usable_determinations = [d for d in determinations if _usable(d)]
    report.usable_determinations_seen = len(usable_determinations)
    fetched = [
        d["fetched_at"] for d in usable_determinations if isinstance(d.get("fetched_at"), datetime)
    ]
    if fetched:
        newest: datetime = max(fetched)
        report.newest_capture_at = newest
        report.capture_age_hours = (now - newest).total_seconds() / 3600.0
    elif usable_determinations:
        # Usable captures exist and NONE carried a readable ``fetched_at``. The
        # staleness gate below is `capture_age_hours is not None and ...`, so an
        # `isinstance` filter that quietly emptied this list would switch the
        # gate off without a sound. Record it and refuse to pass instead.
        report.capture_age_unmeasurable = True

    report.expected_rows = len(ledger_rows)
    report.distinct_contracts = len({str(r.get("contract_id") or "") for r in ledger_rows})

    verdicts: list[RowVerdict] = []
    contracts_with_determination: set[str] = set()
    for row in ledger_rows:
        contract_id = str(row.get("contract_id") or "")
        state, venue_result, detail = _classify(row, by_ticker.get(contract_id, []))
        quarantined = bool(row.get("quarantined"))
        if quarantined:
            report.quarantined_rows += 1
        if state in (AGREE, MISMATCH, UNREADABLE, OURS_MISSING):
            contracts_with_determination.add(contract_id)
        verdicts.append(
            RowVerdict(
                contract_id=contract_id,
                prediction_id=(
                    str(row.get("prediction_id")) if row.get("prediction_id") is not None else None
                ),
                state=state,
                our_outcome=(None if row.get("outcome") is None else bool(row.get("outcome"))),
                venue_result=venue_result,
                quarantined=quarantined,
                detail=detail,
            )
        )

    report.state_counts = dict(Counter(v.state for v in verdicts))
    report.venue_settled_scalar = len(_finalized_scalar_contracts(usable_determinations))
    report.distinct_contracts_with_determination = len(contracts_with_determination)
    report.agreements = report.state_counts.get(AGREE, 0)
    report.mismatches = report.state_counts.get(MISMATCH, 0)
    report.compared = report.agreements + report.mismatches
    report.inherited_rows = report.state_counts.get(INHERITED, 0)
    report.inherited_mismatches = report.state_counts.get(INHERITED_MISMATCH, 0)
    report.inherited_unfinalized = sum(
        1
        for row in ledger_rows
        if str(row.get("settle_reason") or "") == "venue_determined_unfinalized"
    )
    report.present_rows = report.compared
    # Inherited rows are not missing evidence — they are rows this check has no
    # question about. Leaving them in the subtrahend would turn the settler migration
    # into a rising coverage failure and fail the check for doing the right thing. An
    # inherited row that disagrees with its capture is not missing evidence either:
    # it fails as INHERITED_MISMATCH, and reporting it as "no usable determination"
    # would name the wrong defect.
    report.missing_rows = (
        report.expected_rows
        - report.present_rows
        - report.inherited_rows
        - report.inherited_mismatches
    )
    report.mismatch_examples = [
        {
            "contract_id": v.contract_id,
            "prediction_id": v.prediction_id,
            "our_outcome": v.our_outcome,
            "venue_result": v.venue_result,
            "quarantined": v.quarantined,
            "detail": v.detail,
        }
        for v in verdicts
        if v.state == MISMATCH
    ][:20]
    for v in verdicts:
        if v.state in _FAILING_STATES and v.state not in report.failure_details and v.detail:
            report.failure_details[v.state] = f"{v.contract_id}: {v.detail}"

    # ---- Disagreement region -------------------------------------------------
    # Sized over DISTINCT CONTRACTS, not rows: several ledger identities settle the
    # same contract, and a row-weighted count would inflate the evidence by the
    # number of models holding an opinion.
    seen: set[str] = set()
    for v in verdicts:
        if v.state not in (AGREE, MISMATCH) or v.contract_id in seen:
            continue
        seen.add(v.contract_id)
        if v.venue_result == VENUE_YES:
            report.venue_yes += 1
        else:
            report.venue_no += 1
        if v.our_outcome:
            report.ours_yes += 1
        else:
            report.ours_no += 1

    # An inverted or side-swapped scorer disagrees with the venue on EVERY
    # settlement, so every compared contract could have exposed it.
    report.region_inversion = len(seen)
    # A scorer that can only emit NO is invisible on venue-NO settlements; only a
    # venue-YES settlement can expose it. And vice versa.
    report.region_always_no = report.venue_yes
    report.region_always_yes = report.venue_no

    # How recently the SETTLE path produced one of the rows being compared. A
    # settler that silently stops resolving contracts leaves the window holding
    # only old rows, which still agree with their old determinations — a green
    # run over a system that has scored nothing new for a month.
    # `verdicts` is built one per ledger row, in order, so the zip is positional.
    # `strict=True` raises ValueError if the two ever differ in LENGTH; it does
    # NOT catch a reordering, so if `verdicts` is ever built by a sort or a
    # filter-and-reassemble, this pairing must be re-derived rather than trusted.
    compared_rows = [
        row for row, v in zip(ledger_rows, verdicts, strict=True) if v.state in (AGREE, MISMATCH)
    ]
    settled = [r["settled_at"] for r in compared_rows if isinstance(r.get("settled_at"), datetime)]
    if settled:
        newest_settled: datetime = max(settled)
        report.newest_settlement_at = newest_settled
        report.settlement_age_hours = (now - newest_settled).total_seconds() / 3600.0
    elif compared_rows:
        # Rows were compared and none carried a readable `settled_at`. The gate
        # below is `settlement_age_hours is not None and ...`, so leaving this
        # silent would switch it off exactly the way the capture-side gate was
        # switched off before `capture_age_unmeasurable` existed.
        report.settlement_age_unmeasurable = True

    # ---- Verdict -------------------------------------------------------------
    failing = sum(report.state_counts.get(state, 0) for state in _FAILING_STATES)
    if failing:
        report.verdict = FAIL
        if report.mismatches:
            report.reasons.append(
                f"{report.mismatches} row(s) disagree with the venue's own determination"
            )
        for state in sorted(_FAILING_STATES - {MISMATCH}):
            n = report.state_counts.get(state, 0)
            if n:
                example = report.failure_details.get(state)
                report.reasons.append(
                    f"{n} row(s): {state}" + (f" — e.g. {example}" if example else "")
                )
        if report.missing_rows:
            report.reasons.append(
                f"coverage {report.present_rows}/{report.expected_rows} — a settled row "
                "with no usable determination is a failure of this check, not an "
                "excluded row"
            )
        return report

    if report.compared == 0:
        report.verdict = INSUFFICIENT
        report.reasons.append("nothing to compare: no settled rows in the window")
        return report

    if report.venue_yes < min_arm or report.venue_no < min_arm:
        report.verdict = INSUFFICIENT
        report.reasons.append(
            f"the disagreement region has not been sampled on both arms: "
            f"venue YES={report.venue_yes}, venue NO={report.venue_no} over "
            f"{report.region_inversion} distinct contract(s), minimum {min_arm} each. "
            "A one-armed sample cannot distinguish a correct scorer from one that "
            "always answers the same way."
        )
        return report

    if report.capture_age_unmeasurable:
        report.verdict = INSUFFICIENT
        report.reasons.append(
            "usable captures exist but none carried a readable `fetched_at`: the "
            "staleness gate cannot run, and a gate that silently switches itself "
            "off is the one shape that turns a dead capture path green"
        )
        return report

    if report.capture_age_hours is not None and report.capture_age_hours > max_capture_age_hours:
        report.verdict = INSUFFICIENT
        report.reasons.append(
            f"newest USABLE capture is {report.capture_age_hours:.1f}h old (limit "
            f"{max_capture_age_hours:.0f}h): the capture path may be dead, and a "
            "domain with no new settlements would otherwise read as green forever"
        )
        return report

    if report.settlement_age_unmeasurable:
        report.verdict = INSUFFICIENT
        report.reasons.append(
            "rows were compared but none carried a readable `settled_at`: the "
            "settle-path staleness gate cannot run, and `_LEDGER_SQL` already "
            "requires `settled_at IS NOT NULL`, so this is more anomalous than a "
            "missing capture timestamp, not less"
        )
        return report

    if (
        report.settlement_age_hours is not None
        and report.settlement_age_hours > max_settlement_age_hours
    ):
        report.verdict = INSUFFICIENT
        report.reasons.append(
            f"newest COMPARED settlement is {report.settlement_age_hours:.1f}h old "
            f"(limit {max_settlement_age_hours:.0f}h): the settle path may be dead. "
            "Old rows agreeing with their old determinations is not evidence that "
            "anything is being scored today"
        )
        return report

    report.verdict = PASS
    report.reasons.append(
        f"{report.agreements}/{report.expected_rows} settled row(s) agree with the "
        f"venue; both arms sampled (YES={report.venue_yes}, NO={report.venue_no})"
    )
    return report


# ---------------------------------------------------------------------------
# DB access — read-only, quarantine-visible
# ---------------------------------------------------------------------------

# NO `AND NOT COALESCE(quarantined, FALSE)`. See the module docstring: a check
# that hides flagged rows from itself goes green by erasing its own evidence.
_LEDGER_SQL = """
SELECT prediction_id, contract_id, model_id, model_version, outcome, settled_at,
       settle_reason, quarantined, quarantine_reason
  FROM alpha_event_ledger
 WHERE domain = %s
   AND settled_at IS NOT NULL
   AND NOT COALESCE(is_backtest, FALSE)
   AND settled_at >= %s
 ORDER BY settled_at
"""

_DETERMINATION_SQL = """
SELECT determination_id, requested_ticker, venue_ticker, venue_result, venue_status,
       attachment, fetched_at, http_status, fetch_error
  FROM venue_determination
 WHERE requested_ticker = ANY(%s)
"""

# Freshness is a property of the CAPTURE PATH, not of the contracts that happen to
# be in the window, so it is read domain-wide and independently of the join.
_FRESHNESS_SQL = """
SELECT determination_id, requested_ticker, venue_ticker, venue_result, venue_status,
       attachment, fetched_at, http_status, fetch_error
  FROM venue_determination
 WHERE domain = %s
   AND fetched_at >= %s
"""

# Informational only (never part of the verdict): venue-settled markets with no
# settled ledger row in the window, among the markets our ledger HOLDS (a non-backtest
# row of any kind). A market we never traded has nothing for our settler to resolve, so
# it is not one "our settler is not resolving" (the caveat's claim): since 2026-10-18 the
# live trader's configured arm captures such markets for economics (verify_semantics F3).
# This narrows the orphan count only; `_LEDGER_SQL` (the denominator) is untouched.
#
# Planned serially. On gmk, 2026-10-16 07:13Z, venue_determination crossed 3072 pages
# (24 MB) and the planner gave this query a 2-worker Parallel Hash Left Join over
# alpha_event_ledger; leader + 2 workers at work_mem 9614kB x hash_mem_multiplier 2
# outgrew the db container's 64 MB /dev/shm (psycopg2.errors.DiskFull: could not resize
# shared memory segment), the check wrote no report, and R1/weather FAILed. Measured
# there: max_parallel_workers_per_gather 0 and 1 pass, 2 fails. The SET rides in the SAME
# execute as the SELECT because every fetch_all_dicts call borrows a pooled connection
# and putconn rolls its transaction back: a SET sent as its own call would be undone (or
# land on another connection) before this query ran. LOCAL ends it with this transaction,
# so nothing leaks into the pool. psycopg2 returns the last statement's rows.
#
# No nested loops (2026-11-29). The planner expects almost no ticker to survive the
# anti-join, then runs the EXISTS once per survivor through
# `alpha_event_ledger_natural_key`, where `contract_id` is the third column, so each
# probe reads the whole index. Crypto (329k determinations, 2.06M ledger rows) ran
# 87 minutes without finishing, and Release Gate Sync hit its 15-minute timeout
# every night. Measured on gmk with this setting: 1.8 s. It changes the plan only.
_VENUE_SETTLED_SQL = """
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL enable_nestloop = off;
SELECT DISTINCT d.requested_ticker
  FROM venue_determination d
  LEFT JOIN alpha_event_ledger l
    ON l.contract_id = d.requested_ticker
   AND l.settled_at IS NOT NULL
   AND NOT COALESCE(l.is_backtest, FALSE)
 WHERE d.domain = %s
   AND d.fetched_at >= %s
   AND d.fetch_error IS NULL
   AND d.attachment = 'confirmed'
   AND d.venue_result IN ('yes', 'no', 'scalar')
   AND l.prediction_id IS NULL
   AND EXISTS (SELECT 1 FROM alpha_event_ledger o
                WHERE o.contract_id = d.requested_ticker
                  AND NOT COALESCE(o.is_backtest, FALSE))
"""


def _utcnow() -> datetime:
    """The run's wall clock, and the ONE place `main()` reads it.

    The freshness gates (`--max-capture-age-hours`, `--max-settlement-age-hours`) compare
    rows against this instant, so a test that pins its rows to a fixed date must pin this
    too. Reading `datetime.now` inline made `main()`'s end-to-end tests expire 48h after
    they were written — one went red on 2026-09-19 16:00Z, and the rest kept passing on
    staleness rather than on the behaviour each one names.
    """
    return datetime.now(UTC)


def _load(db: Any, domain: str, since: datetime) -> tuple[list[dict], list[dict], int]:
    ledger_rows = db.fetch_all_dicts(_LEDGER_SQL, (domain, since))
    tickers = sorted({str(r.get("contract_id") or "") for r in ledger_rows if r.get("contract_id")})
    determinations: list[dict] = []
    if tickers:
        determinations = db.fetch_all_dicts(_DETERMINATION_SQL, (tickers,))
    # Freshness rows carry no ledger join at all — they exist so the capture
    # path's age is a property of the PATH and not of whichever contracts happen
    # to be in the window. Deduped on the row's own primary key, so a capture
    # returned by both queries is counted once.
    freshness = db.fetch_all_dicts(_FRESHNESS_SQL, (domain, since))
    known = {str(d.get("determination_id")) for d in determinations}
    for row in freshness:
        if str(row.get("determination_id")) not in known:
            determinations.append(row)
    orphans = db.fetch_all_dicts(_VENUE_SETTLED_SQL, (domain, since))
    return (
        ledger_rows,
        determinations,
        frozenset(str(r.get("requested_ticker") or "") for r in orphans) - {""},
    )


def _render(report: AgreementReport, *, window_hours: float) -> str:
    lines = [
        f"determination agreement — domain={report.domain} window={window_hours:.0f}h",
        f"  VERDICT: {report.verdict}",
    ]
    for reason in report.reasons:
        lines.append(f"    - {reason}")
    lines += [
        "  coverage:",
        f"    expected rows           : {report.expected_rows}",
        f"    present (compared)      : {report.present_rows}",
        f"    missing determination   : {report.missing_rows}",
        f"    inherited from venue    : {report.inherited_rows} (settled ON the venue's "
        "verdict and still holding it — excluded, not compared)",
        f"    inherited, disagrees    : {report.inherited_mismatches} (claims the venue's "
        "verdict, holds the opposite — a copy defect)",
        f"    24h-fallback settles    : {report.inherited_unfinalized} (settled on a "
        "DETERMINED verdict the venue had not finalized within 24h — in any state above)",
        f"    distinct contracts      : {report.distinct_contracts} "
        f"({report.distinct_contracts_with_determination} with a determination)",
        f"    quarantined rows seen   : {report.quarantined_rows} (compared, never filtered)",
        "  agreement:",
        f"    agree                   : {report.agreements}",
        f"    mismatch                : {report.mismatches}",
        f"    per-state               : {report.state_counts}",
        "  disagreement region (distinct contracts that COULD have exposed each shape):",
        f"    inversion / side swap   : {report.region_inversion}",
        f"    scorer stuck on NO      : {report.region_always_no} (needs a venue YES)",
        f"    scorer stuck on YES     : {report.region_always_yes} (needs a venue NO)",
        f"    wrong station/geometry  : {report.region_boundary}",
        f"    venue YES/NO            : {report.venue_yes}/{report.venue_no}",
        f"    ours  YES/NO            : {report.ours_yes}/{report.ours_no}",
        "  capture path:",
        f"    determinations seen     : {report.determinations_seen} (all rows, "
        f"{report.usable_determinations_seen} usable)",
        f"    newest usable capture   : {report.newest_capture_at}",
        f"    age (hours)             : {report.capture_age_hours}"
        + ("  [UNMEASURABLE]" if report.capture_age_unmeasurable else ""),
        "  settle path:",
        f"    newest compared settle  : {report.newest_settlement_at}",
        f"    age (hours)             : {report.settlement_age_hours}"
        + ("  [UNMEASURABLE]" if report.settlement_age_unmeasurable else ""),
        f"    venue-settled, ledger open: {report.venue_settled_ledger_open} (informational)",
        f"    venue settled at a price  : {report.venue_settled_scalar} contract(s) (a last "
        "fair price, result 'scalar'; informational)",
        f"    unlabelled venue copies   : {report.unlabelled_copies_after_epoch} "
        f"(settle_reason NULL/empty after {UNLABELLED_COPY_EPOCH.isoformat()}; informational"
        + (", WARN)" if report.unlabelled_copies_after_epoch else ")"),
    ]
    if report.mismatch_examples:
        lines.append("  mismatches:")
        for example in report.mismatch_examples:
            lines.append(
                f"    {example['contract_id']}: ours={example['our_outcome']} "
                f"venue={example['venue_result']!r} quarantined={example['quarantined']}"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--domain", default="weather")
    parser.add_argument(
        "--since-hours",
        type=float,
        default=720.0,
        help="lookback as a DURATION from now (an instant, never a civil day)",
    )
    parser.add_argument(
        "--min-arm",
        type=int,
        default=1,
        help="minimum settlements needed on EACH arm (venue YES and venue NO) "
        "before a green run counts as evidence",
    )
    parser.add_argument(
        "--max-capture-age-hours",
        type=float,
        default=48.0,
        help="INSUFFICIENT when the newest USABLE capture is older than this",
    )
    parser.add_argument(
        "--max-settlement-age-hours",
        type=float,
        default=48.0,
        help="INSUFFICIENT when the newest COMPARED settlement is older than this "
        "— a dead settler otherwise reads green over old agreeing rows",
    )
    parser.add_argument("--json", dest="json_path", default=None)
    args = parser.parse_args(argv)

    now = _utcnow()
    since = now - timedelta(hours=args.since_hours)

    from sibyl.db import get_db

    db = get_db()
    ledger_rows, determinations, orphans = _load(db, args.domain, since)
    report = evaluate_agreement(
        ledger_rows,
        determinations,
        domain=args.domain,
        now=now,
        min_arm=args.min_arm,
        max_capture_age_hours=args.max_capture_age_hours,
        max_settlement_age_hours=args.max_settlement_age_hours,
    )
    report.venue_settled_ledger_open = len(orphans)
    # A last-fair-price cell (#2393) never gets a settled ledger row: its record-only row
    # is excluded by design. It is an orphan the settler did NOT fail on, so the caveat
    # counts it apart (it is in ``venue_settled_scalar`` too).
    # A market under the venue's outcome review (#2394) has no settled ledger row BY
    # DESIGN (the settler pends it), so it is named apart and counted neither as a
    # settler orphan nor as a #2393 price cell (round 2 low).
    caps: dict[str, list[dict[str, Any]]] = {}
    for d in determinations:
        caps.setdefault(str(d.get("requested_ticker") or ""), []).append(d)
    reviewed = {t for t in orphans if _review(caps.get(t, []))[0] == UNDER_REVIEW}
    priced = (orphans - reviewed) & _finalized_scalar_contracts(determinations)
    unsettled = len(orphans) - len(priced) - len(reviewed)
    if unsettled and report.verdict == PASS:
        # Not a verdict state — see the field's docstring — but a green run must
        # carry the caveat rather than print it under a heading nobody reads.
        report.reasons.append(
            f"CAVEAT: {unsettled} market(s) the venue settled carry no settled ledger "
            "row in this window. In-flight settlements land here legitimately; a "
            "persistently large value means our settler is not resolving markets "
            "the venue has resolved. Promoting this to a verdict state is an "
            "operator decision (see src/sibyl/reality/README.md)"
            + (
                f". Not counted: {len(priced)} last-fair-price cell(s), excluded from "
                "settlement by design (#2393)"
                if priced
                else ""
            )
            + (
                f". Not counted: {len(reviewed)} market(s) under the venue's outcome "
                "review, pending by design (#2394)"
                if reviewed
                else ""
            )
        )
    if report.unlabelled_copies_after_epoch:
        # #2349. Whatever the verdict: a WARN, never a state. The verdict above never
        # read this count, so these rows cannot flip it; they only pad the AGREEs.
        report.reasons.append(
            f"WARN: {report.unlabelled_copies_after_epoch} weather row(s) settled after "
            f"{UNLABELLED_COPY_EPOCH.isoformat()} carry settle_reason NULL/empty. Since #2313 "
            "the weather settler only copies the venue, so each is a venue copy the "
            "position path did not label (#2349), compared here as a derived verdict: "
            "an AGREE the venue gave itself. A provable backfill labels them"
        )

    print(_render(report, window_hours=args.since_hours))
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(report.to_dict(), indent=2, default=str))
        print(f"  json → {args.json_path}")

    return _EXIT_FOR_VERDICT[report.verdict]


if __name__ == "__main__":
    sys.exit(main())
