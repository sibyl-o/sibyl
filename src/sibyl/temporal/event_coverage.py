"""The `event_coverage` clock: are there scheduled events for this domain today?

Sourced from the schedule tables Sibyl ALREADY ingests — measured 2026-09-07:

    nhl_games   1,336 future games through 2027-04-11  (game_type R / PR / P)
    mlb_games     277 future games through 2026-09-27
    games (NFL)   272 future games through 2027-01-10

No hand-maintained calendar (the operator refused to own one, and staleness
has already burned this system) and no network call on the monitoring path.

THE FORWARD-WINDOW INVARIANT. Panel review's objection to deriving coverage
from an ingested table: a silently-stopped ingestion pipeline shrinks the
forward window until it looks exactly like an off-season — the same conflation
this layer exists to remove, one level down. The answer is structural: a
provider may say QUIET only while it can show positive coverage at least
`horizon_days` AHEAD of the day being judged. A table whose last known event is
nearer than that is EXHAUSTED and the reading is UNKNOWN. Staleness becomes a
measured state instead of a silent one.

ACTIVE carries no such burden — an event scheduled today is positive evidence
regardless of what the table knows about next week. Only QUIET is the claim an
empty table could fake.

A SLATE TO PRICE, NOT AN EVENT TODAY. The first replay against the real
ledger (2026-09-07) said QUIET on 61/71 economics days, 11 NFL days and the
MLB All-Star break — every one a day WITH rows. The rows were listed
contracts being priced ahead of their events: 12 KXNFLGAME lines on a Sunday
eleven days before kickoff, a KXGDP strike months before its release. Event
day is a SETTLEMENT fact; activity is gated on whether a slate exists. So a
day is ACTIVE when an event falls within `ACTIVE_LOOKAHEAD_DAYS`, not only
when one falls today. Day granularity still: a rained-out game or a
doubleheader does not change the answer, and `mlb_games.doubleheader` is
irrelevant here — two games on one day is one day with a slate.

PURE. The SQL and the FOMC calendar live behind the injected
``fetch(domain, as_of) -> ScheduleWindow`` (see `fetchers.py`), so every rule
is testable without Postgres and a DB outage becomes a reading, not an
exception. This runs on the trading loop's warning path and must never raise.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

from sibyl.temporal import Expectation, Reading

#: Domains with genuinely no schedule to be absent from: a 24/7 market, or a
#: contract listed every single day (Kalshi runs a high-temperature market per
#: city daily). ACTIVE without consulting any table.
#:
#: Panel review (PR #2145) struck economics, equities and futures from this
#: set, and was right to. Putting economics here turned 61/71 FALSE_QUIET into
#: 71/71 ACTIVE by fiat — and the replay on the corrected basis then showed six
#: ACTIVE days with zero rows (07-25 Sat, 07-27 Mon, 08-03 Mon, 08-09 Sun,
#: 08-24 Mon, 09-04 Fri): weekdays on which the book had nothing to do, a real
#: state the fiat made unexpressible. Equities was worse: Festina is a weekly
#: Monday-evening book, so "always covered" read ACTIVE-with-zero-rows on 16 of
#: 21 sessions — wrong three days in four, in a warning template shared across
#: domains, which trains the operator to ignore the note for every domain.
#: Annotate-only is not a licence to be confidently wrong.
ALWAYS_COVERED: frozenset[str] = frozenset({"crypto", "weather"})

#: Domains whose coverage comes from an ingested schedule via ``fetch``.
SCHEDULED: frozenset[str] = frozenset({"nhl", "mlb", "nfl"})

#: Domains this clock CANNOT yet answer for, declared rather than accidental.
#:
#: Each reads UNKNOWN with the reason below — loud in the report, never a
#: page, and true. The phase-2 source for all three is the same: the listed
#: contracts the book is actually polling (`contract_ids` in `_poll_cycle`),
#: which is evidence, where a schedule window is inference.
#:
#: A Festina-TIMER-derived clock for equities (ACTIVE on the systemd run day,
#: QUIET with coverage_until = next run) was proposed by four legs of panel
#: review round 1 and REFUSED by the operator, on Gemini's and Kimi's argument:
#: a clock read from the timer models PROCESS EXECUTION, not market
#: expectation, and it is a hand-maintained calendar in all but name — the
#: thing this package's rules forbid. A broken or moved timer would then read
#: QUIET on the Tuesday it failed and hide the missing trades: the STOP
#: direction. The listings source is the only honest successor. The cost of
#: refusing it — every equities replay day is UNKNOWN by construction — is
#: made visible instead: the harness reports a 100%-UNKNOWN domain as
#: UNVALIDATED, so exit 0 no longer reads as "equities works".
#:
#: `test_registry` pins that every domain reading this clock is in EXACTLY ONE
#: of SCHEDULED / ALWAYS_COVERED / NO_SOURCE_YET. The first version of that
#: invariant was written after the synthetic fixtures found equities in NEITHER
#: set and reading UNKNOWN by accident; the difference between then and now is
#: that the UNKNOWN is declared and says why.
NO_SOURCE_YET: dict[str, str] = {
    "economics": (
        "contracts are listed continuously and releases only SETTLE them; the "
        "release calendar answers print_schedule's question, not this one. No "
        "listing source yet"
    ),
    "equities": (
        "Festina is a weekly book; its cadence is Sibyl's own timer, not a venue "
        "schedule. Not modelled yet — reading ACTIVE here was wrong 16 of 21 days"
    ),
    "futures": "coverage would be the CME session plus roll schedule; not modelled yet",
}

#: Minimum positive forward coverage required before QUIET is allowed. Must be
#: at least the liveness window it will feed (5 business days ≈ 7 calendar),
#: or a stall could hide inside it.
FORWARD_HORIZON_DAYS = 7

#: How far AHEAD a scheduled event makes today ACTIVE.
#:
#: A book is active while it has a SLATE TO PRICE, and it starts pricing well
#: before the event. Measured on the first replay against the real ledger:
#: `sibyl-paper-nfl` wrote 12 distinct KXNFLGAME contracts on 2026-08-30, a
#: Sunday with no game, eleven days before Week-1 kickoff; `sibyl-paper-mlb`
#: wrote a KXMLBGAME row on the 2026-07-13 All-Star break. "Is there an event
#: TODAY" said QUIET on both — the dangerous direction, hiding real activity —
#: and the harness's STOP condition caught it. "Is there an event within the
#: next 14 days" is what a book actually responds to. 14 covers the measured
#: 11-day NFL lead with margin and still leaves NHL's July QUIET.
ACTIVE_LOOKAHEAD_DAYS = 14


@dataclass(frozen=True)
class ScheduleWindow:
    """What a schedule source knows, for one (domain, as_of) query.

    ``event_days`` — calendar days on which ≥1 event is scheduled, in a window
    around ``as_of`` (the fetcher decides how wide; it only needs to include
    ``as_of`` itself for the ACTIVE test).
    ``horizon`` — the LAST day the source knows about at all (``max`` over the
    whole table), or ``None`` if it knows nothing. This is the forward-coverage
    evidence.
    ``source`` — provenance, for the reason string.
    """

    event_days: frozenset[date]
    horizon: date | None
    source: str


FetchFn = Callable[[str, date], ScheduleWindow]


class EventCoverageProvider:
    clock = "event_coverage"

    def __init__(
        self,
        fetch: FetchFn,
        *,
        horizon_days: int = FORWARD_HORIZON_DAYS,
        lookahead_days: int = ACTIVE_LOOKAHEAD_DAYS,
    ) -> None:
        self._fetch = fetch
        self._horizon_days = horizon_days
        self._lookahead_days = lookahead_days

    def read(self, domain: str, as_of: date) -> Reading:
        if domain in ALWAYS_COVERED:
            return Reading(
                clock=self.clock,
                state=Expectation.ACTIVE,
                reason=f"{domain} has continuous coverage — no schedule to be absent from",
            )
        if domain in NO_SOURCE_YET:
            # Declared, not accidental: the honest answer today is "cannot tell",
            # said with the reason, rather than an ACTIVE the data contradicts.
            return Reading(
                clock=self.clock,
                state=Expectation.UNKNOWN,
                reason=f"{domain}: {NO_SOURCE_YET[domain]}",
            )
        if domain not in SCHEDULED:
            return Reading(
                clock=self.clock,
                state=Expectation.UNKNOWN,
                reason=f"no coverage source for domain {domain!r}",
            )

        try:
            window = self._fetch(domain, as_of)
        except Exception as exc:  # noqa: BLE001 — fail-soft; a DB outage is a reading, not a crash
            return Reading(
                clock=self.clock,
                state=Expectation.UNKNOWN,
                reason=f"schedule source unavailable: {type(exc).__name__}: {exc}",
                broken=True,
            )

        # ACTIVE while there is a slate to price: an event today OR within the
        # lookahead. Books price Week 1 eleven days out; the All-Star break has
        # next week's games on it. Event-day-only said QUIET on both (replay 1).
        slate_end = as_of + timedelta(days=self._lookahead_days)
        upcoming = sorted(d for d in window.event_days if as_of <= d <= slate_end)
        if upcoming:
            nearest = upcoming[0]
            if nearest == as_of:
                when = "today"
            else:
                when = f"in {(nearest - as_of).days}d ({nearest.isoformat()})"
            return Reading(
                clock=self.clock,
                state=Expectation.ACTIVE,
                reason=(
                    f"slate to price: {len(upcoming)} event day(s) within "
                    f"{self._lookahead_days}d, nearest {when} ({window.source})"
                ),
            )
        if window.horizon is None:
            return Reading(
                clock=self.clock,
                state=Expectation.UNKNOWN,
                reason=(
                    f"{window.source} knows no scheduled events at all — "
                    "an empty table is not an off-season"
                ),
            )
        need_through = as_of + timedelta(days=self._horizon_days)
        if window.horizon < need_through:
            return Reading(
                clock=self.clock,
                state=Expectation.UNKNOWN,
                reason=(
                    f"forward window exhausted: {window.source} knows through "
                    f"{window.horizon.isoformat()}, need through {need_through.isoformat()} — "
                    "ingestion may have stalled; this is not evidence of an off-season"
                ),
            )
        return Reading(
            clock=self.clock,
            state=Expectation.QUIET,
            reason=(
                f"no event on {as_of.isoformat()}; {window.source} schedule known through "
                f"{window.horizon.isoformat()}"
            ),
            coverage_until=window.horizon,
        )
