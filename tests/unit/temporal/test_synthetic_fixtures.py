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


class TestReplayOneDefectsThroughTheRealRegistry:
    """The three FALSE_QUIET days replay 1 found, end-to-end. Each row was a
    listed contract being priced AHEAD of its event; "event today" hid them.
    """

    def test_nfl_2026_08_30_twelve_week_one_lines_eleven_days_out(self):
        sun, kickoff = date(2026, 8, 30), date(2026, 9, 10)
        v = expectation(
            "nfl",
            sun,
            providers=_stack(ScheduleWindow(frozenset({kickoff}), date(2027, 1, 10), "games")),
        )
        assert v.state is Expectation.ACTIVE, v.reason

    def test_mlb_all_star_break_with_games_later_that_week(self):
        break_day = date(2026, 7, 13)
        w = ScheduleWindow(
            frozenset({date(2026, 7, 16), date(2026, 7, 17)}), date(2026, 9, 27), "mlb_games"
        )
        v = expectation("mlb", break_day, providers=_stack(w))
        assert v.state is Expectation.ACTIVE, v.reason

    def test_nhl_pre_opener_pricing_is_ACTIVE_and_deep_summer_is_still_QUIET(self):
        """2026-09-20 sits inside the lookahead of the 10-01 opener: ACTIVE, the
        safe direction (a silent book then is an alarm, not a hidden one).
        2026-08-15 does not: QUIET, with the whole season as evidence."""
        opener = date(2026, 10, 1)
        w = ScheduleWindow(frozenset({opener}), NHL_LAST, "nhl_games")
        assert (
            expectation("nhl", date(2026, 9, 20), providers=_stack(w)).state is Expectation.ACTIVE
        )
        assert expectation("nhl", date(2026, 8, 15), providers=_stack(w)).state is Expectation.QUIET


class TestOtherDomainsOnDaysTheLedgerNeverSaw:
    def test_equities_reads_UNKNOWN_while_its_venue_clock_still_answers(self):
        """Panel review (PR #2145): "always covered" read ACTIVE on 16 of 21
        sessions for a weekly book — wrong three days in four. The composed
        verdict is now honestly UNKNOWN (coverage is declared NO_SOURCE_YET and
        UNKNOWN never collapses), but the VENUE clock must still be proven
        end-to-end: Saturday closed with the next open as evidence, Monday open.
        A verdict that went UNKNOWN because every clock went dark would pass a
        weaker test; this one reads the individual clocks."""
        sat, mon = date(2026, 10, 17), date(2026, 10, 19)
        w = ScheduleWindow(frozenset({sat, mon}), date(2027, 1, 1), "x")
        for day, venue_state, venue_text in (
            (sat, Expectation.QUIET, "NYSE closed"),
            (mon, Expectation.ACTIVE, "NYSE session"),
        ):
            v = expectation("equities", day, providers=_stack(w))
            assert v.state is Expectation.UNKNOWN, (day, v.reason)
            assert v.broken is False, "declared, not an instrument failure"
            by_clock = {r.clock: r for r in v.readings}
            assert by_clock["venue_session"].state is venue_state, (day, v.reason)
            assert venue_text in by_clock["venue_session"].reason
            assert by_clock["event_coverage"].state is Expectation.UNKNOWN
            assert "weekly book" in by_clock["event_coverage"].reason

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

    def test_nfl_midweek_is_ACTIVE_because_sunday_is_on_the_slate(self):
        """A Tuesday in-season has no game, but next Sunday's lines are being
        priced — replay 1 measured an 11-day lead. Only a window with NO
        upcoming event within the lookahead is QUIET."""
        sun, tue, next_sun = date(2026, 11, 8), date(2026, 11, 10), date(2026, 11, 15)
        w = ScheduleWindow(frozenset({sun, next_sun}), date(2027, 1, 10), "games")
        assert expectation("nfl", sun, providers=_stack(w)).state is Expectation.ACTIVE
        assert expectation("nfl", tue, providers=_stack(w)).state is Expectation.ACTIVE
        # and the same Tuesday with nothing ahead inside the lookahead
        w_empty_ahead = ScheduleWindow(frozenset({sun}), date(2027, 1, 10), "games")
        assert expectation("nfl", tue, providers=_stack(w_empty_ahead)).state is Expectation.QUIET
