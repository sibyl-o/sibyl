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

DAY GRANULARITY, deliberately. The consumer asks "should this domain have
produced any rows in the last N days". At that grain a rained-out game or a
doubleheader does not change the answer, and game-level precision would make
every postponement a false alarm. `mlb_games.doubleheader` is therefore
irrelevant here: two games on one day is one ACTIVE day.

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

#: Domains with no schedule to be absent from. 24/7 markets, a contract
#: listed every single day (Kalshi runs a high-temperature market per city
#: daily), or a book whose "events" ARE the venue session — equities and
#: futures trade every NYSE/CME day, so their coverage is exactly what
#: `venue_session` already reads, and this clock has nothing independent to
#: add. ACTIVE without consulting any table; the venue clock decides.
#:
#: Found by the synthetic fixtures on their first run: equities was in neither
#: this set nor SCHEDULED, so every equities verdict was UNKNOWN forever, and
#: the fake-based unit tests could not see it. `test_registry` now pins the
#: invariant that every domain reading this clock is in one of the two sets.
ALWAYS_COVERED: frozenset[str] = frozenset({"crypto", "weather", "equities", "futures"})

#: Domains whose coverage comes from an ingested schedule via ``fetch``.
SCHEDULED: frozenset[str] = frozenset({"nhl", "mlb", "nfl", "economics"})

#: Minimum positive forward coverage required before QUIET is allowed. Must be
#: at least the liveness window it will feed (5 business days ≈ 7 calendar),
#: or a stall could hide inside it.
FORWARD_HORIZON_DAYS = 7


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

    def __init__(self, fetch: FetchFn, *, horizon_days: int = FORWARD_HORIZON_DAYS) -> None:
        self._fetch = fetch
        self._horizon_days = horizon_days

    def read(self, domain: str, as_of: date) -> Reading:
        if domain in ALWAYS_COVERED:
            return Reading(
                clock=self.clock,
                state=Expectation.ACTIVE,
                reason=f"{domain} has continuous coverage — no schedule to be absent from",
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
            )

        if as_of in window.event_days:
            return Reading(
                clock=self.clock,
                state=Expectation.ACTIVE,
                reason=f"event scheduled {as_of.isoformat()} ({window.source})",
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
