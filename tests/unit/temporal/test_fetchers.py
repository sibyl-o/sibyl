"""The impure adapters: what SQL they emit, and on what BASIS.

Two things are pinned here that a green provider suite cannot see:

* The timestamptz tables are converted to the **America/New_York civil date**
  before the date is taken. A 19:00 ET game is tomorrow in UTC; ``::date`` on
  the raw stamp would put every evening game on the wrong day. That is the
  basis-not-precision defect class this week's timezone sweep was about, and
  it is pinned as a string assertion on the emitted SQL because it is the one
  place a later "simplification" would silently reintroduce it.
* The horizon is ``max()`` over the WHOLE table, never bounded by the query
  window. The forward-coverage evidence has to describe what the source knows,
  not what was asked about.

The economics adapter is tested against the REAL release tables — computed
from the module, not hardcoded — because those tables are the source.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from sibyl.temporal.fetchers import (
    NFL_GAME_TYPES,
    NHL_GAME_TYPES,
    calendar_schedule_fetch,
    default_fetch,
)

DAY = date(2026, 10, 1)


class _FakeDb:
    """Records every query; answers the day-query and the max-query differently."""

    def __init__(self, days: list[date], horizon: date | None) -> None:
        self.calls: list[tuple[str, list[Any]]] = []
        self._days, self._horizon = days, horizon

    def fetch_all_dicts(self, sql: str, params: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, list(params)))
        if "max(" in sql:
            return [{"h": self._horizon}]
        return [{"d": d} for d in self._days] + [{"d": None}]


class TestBasis:
    @pytest.mark.parametrize("domain", ["nhl", "nfl"])
    def test_timestamptz_tables_take_the_ET_date_not_the_UTC_date(self, domain):
        db = _FakeDb([DAY], date(2027, 4, 11))
        default_fetch(db)(domain, DAY)
        for sql, _ in db.calls:
            assert "AT TIME ZONE 'America/New_York'" in sql, (
                f"{domain}: the civil day of a game is its ET day; taking ::date "
                f"on the raw UTC stamp moves every evening game to tomorrow:\n{sql}"
            )

    def test_mlb_uses_its_civil_date_column_directly(self):
        db = _FakeDb([DAY], date(2026, 9, 27))
        default_fetch(db)("mlb", DAY)
        assert all("game_date" in sql for sql, _ in db.calls)
        assert not any("AT TIME ZONE" in sql for sql, _ in db.calls), (
            "game_date is already a civil date; re-zoning it would be a second basis"
        )


class TestHorizonIsTheWholeTable:
    @pytest.mark.parametrize("domain", ["nhl", "nfl", "mlb"])
    def test_the_max_query_has_no_date_bounds(self, domain):
        db = _FakeDb([], date(2027, 1, 1))
        default_fetch(db)(domain, DAY)
        max_sqls = [(s, p) for s, p in db.calls if "max(" in s]
        assert len(max_sqls) == 1
        sql, params = max_sqls[0]
        assert "BETWEEN" not in sql and ">=" not in sql
        assert not any(isinstance(p, (date, datetime)) for p in params), (
            "a horizon bounded by the query window is not evidence of forward coverage"
        )

    def test_horizon_is_surfaced(self):
        db = _FakeDb([], date(2027, 4, 11))
        w = default_fetch(db)("nhl", DAY)
        assert w.horizon == date(2027, 4, 11)
        assert w.source == "nhl_games"


class TestGameTypeFilters:
    def test_nhl_includes_preseason_the_safe_direction(self):
        """Panel review (PR #2145, 6 of 6 legs) reversed the first draft's
        exclusion. The severity model decides the default: excluding PR when
        Kalshi lists it and the book prices it is QUIET-with-rows — FALSE_QUIET,
        the gating direction, and in the live loop a dead preseason book would
        read "expected: quiet". Including PR when Kalshi does NOT list it is
        FALSE_DEAD — reported, never gates. Every default here errs toward
        FALSE_DEAD. Narrow only after a replay over listed contracts."""
        assert "PR" in NHL_GAME_TYPES
        assert set(NHL_GAME_TYPES) == {"PR", "R", "P"}

    def test_nhl_filter_reaches_both_queries(self):
        db = _FakeDb([], DAY)
        default_fetch(db)("nhl", DAY)
        for sql, params in db.calls:
            assert "game_type = ANY(%s)" in sql
            assert list(NHL_GAME_TYPES) in params

    def test_nfl_counts_every_real_game_type(self):
        assert set(NFL_GAME_TYPES) == {"REG", "WC", "DIV", "CON", "SB"}


class TestWindowAndNulls:
    def test_event_days_come_from_the_query_and_nulls_are_dropped(self):
        db = _FakeDb([DAY, date(2026, 10, 2)], date(2027, 4, 11))
        w = default_fetch(db)("nhl", DAY)
        assert w.event_days == frozenset({DAY, date(2026, 10, 2)})

    def test_the_day_query_brackets_as_of_in_UTC_and_reaches_the_slate(self):
        """The provider's ACTIVE test looks ahead by ACTIVE_LOOKAHEAD_DAYS. If the
        query's forward bound stops short of that, the slate is invisible and
        every pre-event day reads QUIET — replay 1's defect, silently back."""
        from sibyl.temporal.event_coverage import ACTIVE_LOOKAHEAD_DAYS

        db = _FakeDb([], DAY)
        default_fetch(db)("nhl", DAY)
        sql, params = next((s, p) for s, p in db.calls if "max(" not in s)
        start, end = params[0], params[1]
        assert start.tzinfo is UTC and end.tzinfo is UTC
        assert start < datetime(2026, 10, 1, tzinfo=UTC) < end
        slate_edge = datetime(2026, 10, 1, tzinfo=UTC) + timedelta(days=ACTIVE_LOOKAHEAD_DAYS)
        assert end > slate_edge, (
            f"query ends {end.date()} but the provider looks ahead to {slate_edge.date()}"
        )

    def test_the_mlb_date_query_reaches_the_slate_too(self):
        from sibyl.temporal.event_coverage import ACTIVE_LOOKAHEAD_DAYS

        db = _FakeDb([], DAY)
        default_fetch(db)("mlb", DAY)
        sql, params = next((s, p) for s, p in db.calls if "max(" not in s)
        assert params[1] >= DAY + timedelta(days=ACTIVE_LOOKAHEAD_DAYS)


class TestEconomicsAgainstTheRealTables:
    def test_horizon_is_the_EARLIEST_series_exhaustion(self):
        from sibyl.domains.shared.calendar import CPI_DATES, FOMC_DATES, GDP_DATES, JOBS_DATES

        expected = min(
            max(d.date() for d in s) for s in (FOMC_DATES, CPI_DATES, JOBS_DATES, GDP_DATES)
        )
        w = calendar_schedule_fetch()("economics", DAY)
        assert w.horizon == expected, (
            "once ANY one series is blind, coverage is partially exhausted; the union's "
            "max would let three tables vouch for a fourth that knows nothing"
        )

    def test_a_real_fomc_day_is_an_event_day(self):
        from sibyl.domains.shared.calendar import FOMC_DATES

        some_fomc = FOMC_DATES[-1].date()
        w = calendar_schedule_fetch()("economics", some_fomc)
        assert some_fomc in w.event_days

    def test_source_names_all_four_series(self):
        w = calendar_schedule_fetch()("economics", DAY)
        for s in ("fomc", "cpi", "jobs", "gdp"):
            assert s in w.source


class TestDispatch:
    def test_unknown_domain_raises_KeyError_for_the_provider_to_render(self):
        with pytest.raises(KeyError):
            default_fetch(_FakeDb([], None))("bonds", DAY)

    def test_economics_is_not_dispatched_it_is_declared_no_source_yet(self):
        """The provider returns UNKNOWN for a NO_SOURCE_YET domain before it
        would fetch, so a dispatch entry for economics would be dead code — and
        dead code that LOOKS like the release calendar is how the replay-1
        model would creep back. (The previous name said "always covered";
        round 1 called that the lie it was.)"""
        from sibyl.temporal.event_coverage import NO_SOURCE_YET

        assert "economics" in NO_SOURCE_YET
        with pytest.raises(KeyError):
            default_fetch(_FakeDb([], None))("economics", DAY)
