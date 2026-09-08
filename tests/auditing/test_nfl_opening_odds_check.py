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

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import sibyl.db  # noqa: F401  — so patch("sibyl.db.get_db") resolves the module
from sibyl.auditing.checks.data import _current_nfl_season, check_nfl_opening_odds_coverage


def _fake_db(rows: list[tuple]) -> MagicMock:
    """A get_db() whose cursor yields `rows` in order from fetchone()."""
    cursor = MagicMock()
    cursor.fetchone.side_effect = rows
    cursor.__enter__ = MagicMock(return_value=cursor)
    cursor.__exit__ = MagicMock(return_value=False)
    conn = MagicMock()
    conn.cursor.return_value = cursor
    conn.__enter__ = MagicMock(return_value=conn)
    conn.__exit__ = MagicMock(return_value=False)
    db = MagicMock()
    db.get_connection.return_value = conn
    return db


# The check's first query counts the two required tables; (2,) means both exist.
_TABLES_PRESENT = (2,)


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
        assert f.detail["horizon_days"] == 14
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


class TestRegistration:
    def test_check_is_registered(self):
        from sibyl.auditing.checks import data  # noqa: F401  — side-effect register
        from sibyl.auditing.framework import registered_checks

        ids = {c.check_id for c in registered_checks()}
        assert "nfl_opening_odds_upcoming_coverage" in ids
