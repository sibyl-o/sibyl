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

from sibyl.temporal import Expectation
from sibyl.temporal.event_coverage import (
    ACTIVE_LOOKAHEAD_DAYS,
    ALWAYS_COVERED,
    FORWARD_HORIZON_DAYS,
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

    def test_an_unsupported_domain_is_UNKNOWN(self):
        """An earlier version used "futures" as the exemplar; futures is now
        ALWAYS_COVERED by design (its coverage IS the venue session), so the
        exemplar moved to a domain nothing maps. The property is unchanged."""
        w = ScheduleWindow(event_days=frozenset({DAY}), horizon=NHL_LAST, source="x")
        r = EventCoverageProvider(fetch=_fetch_returning(w)).read("bonds", DAY)
        assert r.state is Expectation.UNKNOWN
        assert "bonds" in r.reason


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

    def test_economics_is_always_covered_because_releases_are_settlements(self):
        """Replay 1: the release-calendar model said QUIET on 61 of 71 economics
        days that HAD rows — KXGDP-26Q1-T2.0 priced on 2026-07-08, months before
        its release. Contracts are listed continuously; releases settle them."""
        assert "economics" in ALWAYS_COVERED

    def test_equities_and_futures_coverage_IS_the_session(self):
        """Their "events" are the NYSE/CME session `venue_session` already
        reads; this clock has nothing independent to add. Found by the
        synthetic fixtures: with equities in neither set, every equities
        verdict was UNKNOWN forever and no fake-based test could see it."""
        assert "equities" in ALWAYS_COVERED
        assert "futures" in ALWAYS_COVERED
        r = EventCoverageProvider(
            fetch=_fetch_returning(ScheduleWindow(frozenset(), None, "x"))
        ).read("equities", DAY)
        assert r.state is Expectation.ACTIVE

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
