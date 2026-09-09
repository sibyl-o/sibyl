"""The `event_coverage` clock: are there scheduled events for this domain today?

Sourced from the schedule tables Sibyl ALREADY ingests — `nhl_games` carries
1,336 future games to 2027-04-11, `mlb_games` 277, `games` (NFL) 272 to
2027-01-10 — measured 2026-09-07. No hand-maintained calendar (the operator
refused to own one; staleness has already burned this system) and no network
call on the monitoring path.

Panel review's objection to deriving coverage from an ingested table was that a
silently-stopped ingestion pipeline shrinks the forward window and reads as
off-season — the same conflation this layer exists to remove, one level down.
The answer is the FORWARD-WINDOW INVARIANT tested here: a provider may only say
QUIET while it can show positive coverage at least `horizon_days` ahead. A
table whose last known event is nearer than that is EXHAUSTED and the reading
is UNKNOWN, never QUIET. Staleness becomes measurable instead of silent.

The provider is pure. The impure part — the SQL, the FOMC calendar — is an
injected `fetch(domain, as_of) -> ScheduleWindow`, so every rule here is tested
without Postgres and a DB outage becomes a reading, not an exception.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from sibyl.temporal import Expectation
from sibyl.temporal.event_coverage import (
    ACTIVE_LOOKAHEAD_DAYS,
    ALWAYS_COVERED,
    FORWARD_HORIZON_DAYS,
    NO_SOURCE_YET,
    SCHEDULED,
    EventCoverageProvider,
    ScheduleWindow,
)

DAY = date(2026, 9, 7)
NHL_OPENER = date(2026, 10, 1)
NHL_LAST = date(2027, 4, 11)


def _fetch_returning(window: ScheduleWindow):
    def fetch(domain: str, as_of: date) -> ScheduleWindow:
        return window

    return fetch


class TestTheNamedIncident:
    def test_nhl_today_is_QUIET_with_next_season_as_evidence(self):
        """2026-09-07: no NHL game, but the 2026-27 schedule is ingested through
        2027-04-11. The provider can SHOW why it expects nothing."""
        w = ScheduleWindow(event_days=frozenset(), horizon=NHL_LAST, source="nhl_games")
        r = EventCoverageProvider(fetch=_fetch_returning(w)).read("nhl", DAY)
        assert r.state is Expectation.QUIET
        assert r.coverage_until == NHL_LAST
        assert "2027-04-11" in r.reason

    def test_nhl_opening_night_is_ACTIVE(self):
        w = ScheduleWindow(event_days=frozenset({NHL_OPENER}), horizon=NHL_LAST, source="nhl_games")
        r = EventCoverageProvider(fetch=_fetch_returning(w)).read("nhl", NHL_OPENER)
        assert r.state is Expectation.ACTIVE


class TestASlateToPriceNotAnEventToday:
    """Replay 1 against the real ledger (2026-09-07) said QUIET on days WITH
    rows: `sibyl-paper-nfl` wrote 12 distinct KXNFLGAME contracts on Sunday
    2026-08-30, eleven days before Week-1 kickoff; `sibyl-paper-mlb` wrote a
    KXMLBGAME row on the All-Star break. A book is active while it has a slate
    to price, and it starts pricing well ahead. "Event today" was the wrong
    question; "event within the lookahead" is what the book responds to.
    """

    def test_the_measured_nfl_lead_is_ACTIVE(self):
        """Sunday 2026-08-30, kickoff 2026-09-10: 11 days out, rows were written."""
        sun, kickoff = date(2026, 8, 30), date(2026, 9, 10)
        w = ScheduleWindow(
            event_days=frozenset({kickoff}), horizon=date(2027, 1, 10), source="games"
        )
        r = EventCoverageProvider(fetch=_fetch_returning(w)).read("nfl", sun)
        assert r.state is Expectation.ACTIVE, r.reason
        assert "slate" in r.reason and "11d" in r.reason

    def test_the_lookahead_covers_the_measured_lead_with_margin(self):
        assert ACTIVE_LOOKAHEAD_DAYS >= 11, (
            "NFL priced Week 1 eleven days out; a shorter lookahead re-hides it"
        )

    def test_the_lookahead_is_exactly_fourteen_days(self):
        """Pinned to the value, not a floor. Four legs (round 1): `>= 11` let
        11, 12 and 13 through, and every boundary fixture derived its distance
        from the constant, so the advertised margin over the measured lead was
        never tested. 14 is a decision; change the number here on purpose."""
        assert ACTIVE_LOOKAHEAD_DAYS == 14

    def test_the_boundary_is_inclusive_at_fourteen_and_exclusive_at_fifteen(self):
        """LITERAL days, deliberately not `ACTIVE_LOOKAHEAD_DAYS ± 1` (Grok:
        a test that tracks the constant cannot see the constant move).
        2026-09-07 → 2026-09-21 is exactly 14 days: ACTIVE. 2026-09-22 is 15:
        QUIET. `d <= slate_end` → `d <` would flip the first (OpenAI, GLM)."""
        day = date(2026, 9, 7)
        w14 = ScheduleWindow(frozenset({date(2026, 9, 21)}), horizon=NHL_LAST, source="games")
        w15 = ScheduleWindow(frozenset({date(2026, 9, 22)}), horizon=NHL_LAST, source="games")
        r14 = EventCoverageProvider(fetch=_fetch_returning(w14)).read("nfl", day)
        r15 = EventCoverageProvider(fetch=_fetch_returning(w15)).read("nfl", day)
        assert r14.state is Expectation.ACTIVE, r14.reason
        assert "14d" in r14.reason
        assert r15.state is Expectation.QUIET, r15.reason

    def test_an_event_beyond_the_lookahead_is_still_QUIET_with_coverage(self):
        """The lookahead is bounded, or NHL's July would read ACTIVE off a
        schedule that starts in October."""
        far = DAY + timedelta(days=ACTIVE_LOOKAHEAD_DAYS + 1)
        w = ScheduleWindow(event_days=frozenset({far}), horizon=NHL_LAST, source="nhl_games")
        r = EventCoverageProvider(fetch=_fetch_returning(w)).read("nhl", DAY)
        assert r.state is Expectation.QUIET

    def test_the_all_star_break_is_ACTIVE_because_next_week_has_games(self):
        break_day = date(2026, 7, 13)
        w = ScheduleWindow(
            event_days=frozenset({date(2026, 7, 16), date(2026, 7, 17)}),
            horizon=date(2026, 9, 27),
            source="mlb_games",
        )
        r = EventCoverageProvider(fetch=_fetch_returning(w)).read("mlb", break_day)
        assert r.state is Expectation.ACTIVE


class TestTheForwardWindowInvariant:
    """Panel review's attack, answered structurally."""

    def test_a_shrunken_forward_window_is_UNKNOWN_not_quiet(self):
        """Ingestion silently stopped: the table's last known game is three
        days out. Off-season looks exactly like this from the inside. The
        provider must refuse to call it quiet."""
        w = ScheduleWindow(
            event_days=frozenset(), horizon=DAY + timedelta(days=3), source="nhl_games"
        )
        r = EventCoverageProvider(fetch=_fetch_returning(w), horizon_days=7).read("nhl", DAY)
        assert r.state is Expectation.UNKNOWN
        assert "exhausted" in r.reason.lower() or "forward" in r.reason.lower()

    def test_exactly_at_the_horizon_is_still_quiet(self):
        w = ScheduleWindow(event_days=frozenset(), horizon=DAY + timedelta(days=7), source="x")
        r = EventCoverageProvider(fetch=_fetch_returning(w), horizon_days=7).read("nhl", DAY)
        assert r.state is Expectation.QUIET

    def test_an_event_today_is_ACTIVE_even_if_the_window_is_short(self):
        """ACTIVE is a positive claim and needs no forward evidence. A game on
        the schedule for today is proof regardless of what the table knows
        about next week."""
        w = ScheduleWindow(event_days=frozenset({DAY}), horizon=DAY, source="x")
        r = EventCoverageProvider(fetch=_fetch_returning(w), horizon_days=7).read("nhl", DAY)
        assert r.state is Expectation.ACTIVE

    def test_no_known_events_at_all_is_UNKNOWN(self):
        """An empty table is not an off-season. It is an empty table."""
        w = ScheduleWindow(event_days=frozenset(), horizon=None, source="nhl_games")
        r = EventCoverageProvider(fetch=_fetch_returning(w)).read("nhl", DAY)
        assert r.state is Expectation.UNKNOWN

    def test_default_horizon_is_at_least_a_week(self):
        """Shorter than the liveness window it feeds, and a stall could hide
        inside it."""
        assert FORWARD_HORIZON_DAYS >= 7


class TestFailSoft:
    def test_a_fetch_exception_becomes_an_UNKNOWN_reading(self):
        """This runs on the trading loop's warning path. A DB outage must become
        a reading that says so — never an exception that kills the cycle, and
        never a QUIET that hides it."""

        def boom(domain: str, as_of: date) -> ScheduleWindow:
            raise ConnectionError("pg down")

        r = EventCoverageProvider(fetch=boom).read("nhl", DAY)
        assert r.state is Expectation.UNKNOWN
        assert "ConnectionError" in r.reason
        assert r.broken is True, "an exception is an instrument failure, flagged, not prose"

    def test_an_unsupported_domain_is_UNKNOWN(self):
        """An earlier version used "futures" as the exemplar; futures is now
        declared NO_SOURCE_YET, so the exemplar moved to a domain nothing maps.
        The property is unchanged."""
        w = ScheduleWindow(event_days=frozenset({DAY}), horizon=NHL_LAST, source="x")
        r = EventCoverageProvider(fetch=_fetch_returning(w)).read("bonds", DAY)
        assert r.state is Expectation.UNKNOWN
        assert "bonds" in r.reason

    def test_declared_unknowns_are_not_broken(self):
        """Declared inability is not instrument failure: no source yet, an
        empty table, an exhausted forward window, an unmapped domain. None of
        these may gate the replay as a broken provider would."""
        empty = ScheduleWindow(frozenset(), None, "nhl_games")
        exhausted = ScheduleWindow(frozenset(), DAY + timedelta(days=3), "nhl_games")
        cases = [
            EventCoverageProvider(fetch=_fetch_returning(empty)).read("equities", DAY),
            EventCoverageProvider(fetch=_fetch_returning(empty)).read("nhl", DAY),
            EventCoverageProvider(fetch=_fetch_returning(exhausted)).read("nhl", DAY),
            EventCoverageProvider(fetch=_fetch_returning(empty)).read("bonds", DAY),
        ]
        for r in cases:
            assert r.state is Expectation.UNKNOWN, r.reason
            assert r.broken is False, r.reason


class TestContinuousDomains:
    def test_crypto_is_always_covered(self):
        """24/7 markets have no schedule to be absent from."""
        r = EventCoverageProvider(
            fetch=_fetch_returning(ScheduleWindow(frozenset(), None, "x"))
        ).read("crypto", DAY)
        assert r.state is Expectation.ACTIVE
        assert "crypto" in ALWAYS_COVERED

    def test_weather_is_always_covered(self):
        """Kalshi lists a high-temperature contract for every city every day."""
        assert "weather" in ALWAYS_COVERED

    def test_always_covered_is_only_the_two_domains_with_no_schedule_at_all(self):
        """Panel review (PR #2145) struck economics, equities and futures. Putting
        economics here turned 61/71 FALSE_QUIET into 71/71 ACTIVE by fiat and
        then read ACTIVE-with-zero-rows on six weekdays the book had nothing to
        do; equities read ACTIVE on 16 of 21 sessions for a weekly book. A fiat
        ACTIVE is an inference asserted past its evidence."""
        assert ALWAYS_COVERED == frozenset({"crypto", "weather"})


class TestDeclaredNoSourceYet:
    """The honest answer for a domain this clock cannot read yet is UNKNOWN,
    said with the reason — not an ACTIVE the ledger contradicts."""

    @pytest.mark.parametrize("domain", sorted(NO_SOURCE_YET))
    def test_declared_domains_read_UNKNOWN_with_their_reason(self, domain):
        r = EventCoverageProvider(
            fetch=_fetch_returning(ScheduleWindow(frozenset({DAY}), NHL_LAST, "x"))
        ).read(domain, DAY)
        assert r.state is Expectation.UNKNOWN, domain
        assert NO_SOURCE_YET[domain] in r.reason

    def test_declared_domains_never_touch_the_fetcher(self):
        def spy(domain: str, as_of: date) -> ScheduleWindow:
            raise AssertionError("no fetch for a domain with no source")

        for domain in NO_SOURCE_YET:
            EventCoverageProvider(fetch=spy).read(domain, DAY)

    def test_the_three_sets_are_disjoint(self):
        """A domain in two sets would answer two ways; the registry pins that
        every event_coverage domain is in exactly one."""
        assert not (set(NO_SOURCE_YET) & ALWAYS_COVERED)
        assert not (set(NO_SOURCE_YET) & SCHEDULED)
        assert not (ALWAYS_COVERED & SCHEDULED)

    def test_every_declared_reason_says_why(self):
        for domain, reason in NO_SOURCE_YET.items():
            assert reason.strip(), domain

    def test_continuous_domains_never_touch_the_fetcher(self):
        calls: list[str] = []

        def spy(domain: str, as_of: date) -> ScheduleWindow:
            calls.append(domain)
            raise AssertionError("fetch must not run for a continuous domain")

        EventCoverageProvider(fetch=spy).read("crypto", DAY)
        assert calls == []


class TestReadingShape:
    def test_reading_names_its_clock_and_source(self):
        w = ScheduleWindow(event_days=frozenset(), horizon=NHL_LAST, source="nhl_games")
        r = EventCoverageProvider(fetch=_fetch_returning(w)).read("nhl", DAY)
        assert r.clock == "event_coverage"
        assert "nhl_games" in r.reason
