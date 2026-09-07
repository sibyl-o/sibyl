"""The ACTIVE branch, proven before October.

Panel review's null test, verbatim: ``def get_state(domain): return QUIET``
scores 100% on a backtest over the ledger's 2026-06-29+ window, because that
window is entirely NHL off-season. A backtest there cannot fail for NHL — it
confirms the provider says QUIET when the book was quiet, which is
unfalsifiable. The operator leaned against synthetic fixtures; the panel was
right that they are the ONLY test of the ACTIVE branch until the season starts.

So these run the REAL venue and print-schedule providers and the REAL
registry, with only the schedule fetch faked — shaped exactly like what
`fetchers.py` returns from the ingested tables — and pin the answers on days
the backtest cannot reach.
"""

from __future__ import annotations

from datetime import date

from sibyl.temporal import Expectation
from sibyl.temporal.event_coverage import EventCoverageProvider, ScheduleWindow
from sibyl.temporal.print_schedule import PrintScheduleProvider
from sibyl.temporal.registry import expectation
from sibyl.temporal.venue_session import VenueSessionProvider

NHL_LAST = date(2027, 4, 11)


def _stack(window: ScheduleWindow):
    return [
        VenueSessionProvider(),
        EventCoverageProvider(fetch=lambda domain, as_of: window),
        PrintScheduleProvider(),
    ]


class TestTheNullTestTheBacktestCannotRun:
    def test_an_in_season_game_day_is_ACTIVE(self):
        """2026-10-15, a Thursday with games on the ingested schedule. A provider
        that always returned QUIET passes every off-season day and fails HERE."""
        thu = date(2026, 10, 15)
        v = expectation(
            "nhl", thu, providers=_stack(ScheduleWindow(frozenset({thu}), NHL_LAST, "nhl_games"))
        )
        assert v.state is Expectation.ACTIVE, v.reason

    def test_the_degenerate_always_quiet_provider_is_caught_by_the_same_day(self):
        """The literal null test. `return QUIET` shaped as a provider."""
        from sibyl.temporal import Reading

        class _AlwaysQuiet:
            clock = "event_coverage"

            def read(self, domain: str, as_of: date) -> Reading:
                return Reading(
                    clock=self.clock,
                    state=Expectation.QUIET,
                    reason="nothing scheduled",
                    coverage_until=NHL_LAST,
                )

        thu = date(2026, 10, 15)
        v = expectation("nhl", thu, providers=[VenueSessionProvider(), _AlwaysQuiet()])
        assert v.state is Expectation.QUIET, (
            "this is the point: a degenerate provider is INDISTINGUISHABLE from a "
            "correct one by verdict alone on any single day — only the fixture that "
            "supplies a real game day (the test above) separates them"
        )


class TestNhlAcrossTheYear:
    def test_summer_with_next_season_ingested_is_QUIET(self):
        """2026-07-15: no game, but the 2026-27 schedule is in the table."""
        v = expectation(
            "nhl",
            date(2026, 7, 15),
            providers=_stack(ScheduleWindow(frozenset(), NHL_LAST, "nhl_games")),
        )
        assert v.state is Expectation.QUIET
        assert "2027-04-11" in v.reason

    def test_summer_BEFORE_next_season_is_published_is_UNKNOWN(self):
        """Every July before the league posts the schedule: the table's last game
        is last season's final. Not quiet — cannot tell. Fail-noisy in the report,
        never a page (that is the consumer's decision)."""
        july = date(2026, 7, 15)
        v = expectation(
            "nhl",
            july,
            providers=_stack(ScheduleWindow(frozenset(), date(2026, 6, 20), "nhl_games")),
        )
        assert v.state is Expectation.UNKNOWN
        assert "exhausted" in v.reason.lower()

    def test_a_shrinking_forward_window_in_season_is_UNKNOWN_not_quiet(self):
        """Ingestion stalled mid-season: last known game three days out, no
        game today. Looks like a break from the inside. Must not read QUIET."""
        d = date(2026, 12, 1)
        v = expectation(
            "nhl", d, providers=_stack(ScheduleWindow(frozenset(), date(2026, 12, 4), "nhl_games"))
        )
        assert v.state is Expectation.UNKNOWN


class TestOtherDomainsOnDaysTheLedgerNeverSaw:
    def test_equities_on_a_saturday_is_QUIET_by_venue_even_with_coverage(self):
        sat = date(2026, 10, 17)
        v = expectation(
            "equities",
            sat,
            providers=_stack(ScheduleWindow(frozenset({sat}), date(2027, 1, 1), "x")),
        )
        assert v.state is Expectation.QUIET
        assert "NYSE closed" in v.reason

    def test_equities_on_the_following_monday_is_ACTIVE(self):
        mon = date(2026, 10, 19)
        v = expectation(
            "equities",
            mon,
            providers=_stack(ScheduleWindow(frozenset({mon}), date(2027, 1, 1), "x")),
        )
        assert v.state is Expectation.ACTIVE

    def test_weather_is_ACTIVE_on_all_three_clocks_every_day(self):
        for d in (date(2026, 7, 4), date(2026, 12, 25), date(2027, 1, 1)):
            v = expectation("weather", d, providers=_stack(ScheduleWindow(frozenset(), None, "x")))
            assert v.state is Expectation.ACTIVE, (d, v.reason)
            assert [r.clock for r in v.readings] == [
                "venue_session",
                "event_coverage",
                "print_schedule",
            ]

    def test_crypto_is_ACTIVE_on_christmas(self):
        v = expectation(
            "crypto", date(2026, 12, 25), providers=_stack(ScheduleWindow(frozenset(), None, "x"))
        )
        assert v.state is Expectation.ACTIVE

    def test_nfl_on_a_bye_free_sunday_is_ACTIVE_and_on_a_tuesday_is_QUIET(self):
        sun, tue = date(2026, 11, 8), date(2026, 11, 10)
        w = ScheduleWindow(frozenset({sun}), date(2027, 1, 10), "games")
        assert expectation("nfl", sun, providers=_stack(w)).state is Expectation.ACTIVE
        assert expectation("nfl", tue, providers=_stack(w)).state is Expectation.QUIET
