"""`nfl_opening_odds_upcoming_coverage` — the freshness assertion that would
have caught the seven-month gap.

`domains/nfl/features/market_features.py` reads five features from
`odds_history` rows with `market_type='opening'`, produced only by the weekly
in-season backfill. That backfill had no timer, and NOTHING asserted the rows
existed — so season 2026 sat at 0 of 272 games covered until an operator
looked by hand on 2026-09-08.

Nothing here opens a database.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import sibyl.db  # noqa: F401  — so patch("sibyl.db.get_db") resolves the module
from sibyl.auditing.checks.data import (
    OPENING_SNAPSHOT_LEAD_DAYS,
    _current_nfl_season,
    check_nfl_opening_odds_coverage,
)


def _conn(cursor: MagicMock) -> MagicMock:
    cursor.__enter__ = MagicMock(return_value=cursor)
    cursor.__exit__ = MagicMock(return_value=False)
    conn = MagicMock()
    conn.cursor.return_value = cursor
    conn.__enter__ = MagicMock(return_value=conn)
    conn.__exit__ = MagicMock(return_value=False)
    db = MagicMock()
    db.get_connection.return_value = conn
    return db


def _fake_db(rows: list[tuple]) -> MagicMock:
    """A get_db() whose cursor yields `rows` in order from fetchone()."""
    cursor = MagicMock()
    cursor.fetchone.side_effect = rows
    return _conn(cursor)


def _queried_window(params: Any, now: datetime) -> tuple[datetime, datetime]:
    """Resolve the [lo, hi) kickoff window the check actually asked for.

    Two param shapes are understood on purpose: timestamps bound directly,
    and the ``(season, horizon_days)`` shape that computed the window inside
    SQL with ``now() + make_interval``. The fixture therefore measures the
    WINDOW the check asks for, not the SQL text it uses to ask — so widening
    the window reddens these tests however it is expressed.
    """
    if len(params) == 3 and isinstance(params[1], datetime):
        return params[1], params[2]
    if len(params) == 2:  # legacy: (season, horizon_days), lower bound = now()
        return now, now + timedelta(days=int(params[1]))
    raise AssertionError(f"unrecognised coverage-query params: {params!r}")


def _db_with_games(games: list[tuple[datetime, bool]], now: datetime) -> MagicMock:
    """A get_db() that answers the coverage query by FILTERING real games.

    `games` is [(kickoff, has_opening_row)]. The counts come from the window
    the check binds, so a game outside that window is not merely uncounted in
    a stub — it is invisible to the check, exactly as in PG.
    """
    state: dict[str, Any] = {}

    def _execute(sql: str, params: Any = None) -> None:
        if "information_schema" in sql:
            state["result"] = _TABLES_PRESENT
            return
        lo, hi = _queried_window(params, now)
        state["window"] = (lo, hi)
        inside = [(k, has) for k, has in games if lo <= k < hi]
        state["result"] = (len(inside), sum(1 for _k, has in inside if not has))

    cursor = MagicMock()
    cursor.execute.side_effect = _execute
    cursor.fetchone.side_effect = lambda: state["result"]
    return _conn(cursor)


# The check's first query counts the two required tables; (2,) means both exist.
_TABLES_PRESENT = (2,)
_NOW = datetime(2026, 9, 8, 11, 0, tzinfo=UTC)


class TestCurrentNflSeason:
    """Season year mirrors nfl_props/parser.py and the wrapper script."""

    def test_september_is_the_calendar_year(self):
        assert _current_nfl_season(datetime(2026, 9, 8, tzinfo=UTC)) == 2026

    def test_december_is_the_calendar_year(self):
        assert _current_nfl_season(datetime(2026, 12, 20, tzinfo=UTC)) == 2026

    def test_january_is_the_previous_calendar_year(self):
        assert _current_nfl_season(datetime(2027, 1, 10, tzinfo=UTC)) == 2026

    def test_february_super_bowl_is_the_previous_calendar_year(self):
        assert _current_nfl_season(datetime(2027, 2, 8, tzinfo=UTC)) == 2026


class TestOpeningOddsCoverage:
    def test_upcoming_game_without_opening_rows_is_warn(self):
        """16 games inside 14 days, 15 uncovered — Week 1 of 2026 before the
        manual recovery run."""
        db = _fake_db([_TABLES_PRESENT, (16, 15)])
        with patch("sibyl.db.get_db", return_value=db):
            f = check_nfl_opening_odds_coverage()

        assert f.ok is False
        assert f.severity == "warn"
        assert f.check_id == "nfl_opening_odds_upcoming_coverage"
        # Raw numbers the verdict was reasoned from travel with the finding.
        assert f.detail["upcoming_games"] == 16
        assert f.detail["games_missing_opening"] == 15
        assert f.detail["games_with_opening"] == 1
        assert f.detail["horizon_days"] == OPENING_SNAPSHOT_LEAD_DAYS
        assert f.detail["measured"] is True
        assert "15/16" in f.summary

    def test_full_coverage_is_ok(self):
        db = _fake_db([_TABLES_PRESENT, (16, 0)])
        with patch("sibyl.db.get_db", return_value=db):
            f = check_nfl_opening_odds_coverage()

        assert f.ok is True
        assert f.severity == "info"
        assert f.detail["upcoming_games"] == 16
        assert f.detail["games_missing_opening"] == 0
        assert f.detail["games_with_opening"] == 16

    def test_never_blocks_deploy(self):
        """A line legitimately not yet posted must not red the pipeline
        (ADR-style: warn, operator-judged)."""
        db = _fake_db([_TABLES_PRESENT, (16, 16)])
        with patch("sibyl.db.get_db", return_value=db):
            f = check_nfl_opening_odds_coverage()
        assert f.severity != "block_deploy"

    def test_no_upcoming_games_is_ok_and_says_so(self):
        """Off-season / bye: upcoming == 0 is a real measurement, not a pass
        by omission."""
        db = _fake_db([_TABLES_PRESENT, (0, 0)])
        with patch("sibyl.db.get_db", return_value=db):
            f = check_nfl_opening_odds_coverage()

        assert f.ok is True
        assert f.detail["upcoming_games"] == 0
        assert "nothing to cover" in f.summary

    def test_db_unavailable_is_explicitly_unmeasured_not_a_pass(self):
        """The whole point: a check that returns ok=True when it could not
        reach PG is the silent pass that hid 0/272 for seven months."""
        db = MagicMock()
        db.get_connection.side_effect = ConnectionError("PG down")
        with patch("sibyl.db.get_db", return_value=db):
            f = check_nfl_opening_odds_coverage()

        assert f.ok is False
        assert f.severity == "warn"
        assert f.summary.startswith("UNMEASURED")
        assert f.detail["measured"] is False

    def test_missing_tables_are_unmeasured_not_a_pass(self):
        db = _fake_db([(0,)])
        with patch("sibyl.db.get_db", return_value=db):
            f = check_nfl_opening_odds_coverage()

        assert f.ok is False
        assert f.summary.startswith("UNMEASURED")
        assert f.detail["measured"] is False


class TestOnlyGamesDueAnOpeningLineAreCounted:
    """The horizon is DERIVED, not chosen.

    An opening line IS the kickoff−7d snapshot, and the producer refuses to
    ask the historical endpoint for a future date. So a game 8-14 days out is
    SUPPOSED to have no opening row. The first cut of this check used a
    14-day horizon and would therefore have warned about correct behaviour
    every single day — on the producer's normal operating point, which is
    how a real 0/272 gets ignored.
    """

    def test_a_game_ten_days_out_is_not_yet_due_and_must_not_warn(self):
        """Its kickoff−7d snapshot is still 3 days in the FUTURE."""
        db = _db_with_games([(_NOW + timedelta(days=10), False)], _NOW)
        with patch("sibyl.db.get_db", return_value=db):
            f = check_nfl_opening_odds_coverage(now=_NOW)

        assert f.ok is True, "warned about a game whose opening snapshot has not happened yet"
        assert f.severity == "info"
        assert f.detail["upcoming_games"] == 0
        assert f.detail["games_missing_opening"] == 0

    def test_a_game_inside_seven_days_without_rows_is_warn(self):
        """Its kickoff−7d snapshot elapsed 2 days ago — the row is genuinely
        overdue, and this is the case the check exists for."""
        db = _db_with_games([(_NOW + timedelta(days=5), False)], _NOW)
        with patch("sibyl.db.get_db", return_value=db):
            f = check_nfl_opening_odds_coverage(now=_NOW)

        assert f.ok is False
        assert f.severity == "warn"
        assert f.detail["upcoming_games"] == 1
        assert f.detail["games_missing_opening"] == 1

    def test_a_due_game_and_a_not_yet_due_game_together(self):
        """The realistic in-season Tuesday: this week's slate is due, next
        week's is not. Only the overdue one may be counted — a check that
        counts both fires every week forever."""
        games = [
            (_NOW + timedelta(days=3), False),  # due, missing -> the real signal
            (_NOW + timedelta(days=4), True),  # due, covered
            (_NOW + timedelta(days=10), False),  # NOT due — must not be counted
            (_NOW + timedelta(days=13), False),  # NOT due
        ]
        db = _db_with_games(games, _NOW)
        with patch("sibyl.db.get_db", return_value=db):
            f = check_nfl_opening_odds_coverage(now=_NOW)

        assert f.detail["upcoming_games"] == 2
        assert f.detail["games_missing_opening"] == 1
        assert "1/2" in f.summary

    def test_a_kicked_off_game_is_behind_the_window(self):
        """The lower bound is still `now`: a game already under way is a
        settlement question, not a freshness one."""
        db = _db_with_games([(_NOW - timedelta(hours=2), False)], _NOW)
        with patch("sibyl.db.get_db", return_value=db):
            f = check_nfl_opening_odds_coverage(now=_NOW)

        assert f.detail["upcoming_games"] == 0

    def test_config_cannot_widen_the_window_back_to_fourteen(self):
        """`opening_coverage_horizon_days` may narrow the window; widening it
        past the producer's lead time cannot find a real defect, only
        re-import the false alarm."""
        db = _db_with_games([(_NOW + timedelta(days=10), False)], _NOW)
        with (
            patch(
                "sibyl.auditing.checks.data._load_audit_config",
                return_value={"nfl_odds": {"opening_coverage_horizon_days": 14}},
            ),
            patch("sibyl.db.get_db", return_value=db),
        ):
            f = check_nfl_opening_odds_coverage(now=_NOW)

        assert f.detail["configured_horizon_days"] == 14
        assert f.detail["horizon_days"] == OPENING_SNAPSHOT_LEAD_DAYS
        assert f.ok is True


class TestRegistration:
    def test_check_is_registered(self):
        from sibyl.auditing.checks import data  # noqa: F401  — side-effect register
        from sibyl.auditing.framework import registered_checks

        ids = {c.check_id for c in registered_checks()}
        assert "nfl_opening_odds_upcoming_coverage" in ids
