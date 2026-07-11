"""Tests for the snap-count continuity extractor (v5, panel family #4).

Contract: usage-overlap continuity + OL continuity + QB starts streak from
snap_counts rows strictly before (season, week), in-season only; missing data
is honest NaN (never a fabricated 1.0 for an unknown roster).
"""

from __future__ import annotations

import math
from unittest.mock import MagicMock

import pytest

from sibyl.domains.nfl.features import snap_continuity as sc
from sibyl.domains.nfl.features.snap_continuity import (
    SNAP_CONTINUITY_FEATURES,
    SnapContinuityFeatureExtractor,
)


@pytest.fixture
def mock_db() -> MagicMock:
    return MagicMock()


@pytest.fixture
def extractor(mock_db: MagicMock) -> SnapContinuityFeatureExtractor:
    return SnapContinuityFeatureExtractor(mock_db)


# (week, pfr_player_id, position, offense_snaps) — the query's column order.
_HOME_ROWS = [
    (1, "QB-A", "QB", 60),
    (1, "T-B", "T", 60),
    (1, "G-C", "G", 60),
    (1, "WR-D", "WR", 50),
    (2, "QB-A", "QB", 65),
    (2, "T-B", "T", 65),
    (2, "G-E", "G", 65),
    (2, "WR-D", "WR", 30),
]

_AWAY_ROWS = [
    (1, "QB-X", "QB", 70),
    (2, "QB-X", "QB", 70),
]


class TestContract:
    def test_exact_feature_keys(self, extractor, mock_db) -> None:
        mock_db.fetch_all.side_effect = [_HOME_ROWS, _AWAY_ROWS]
        f = extractor.extract("KC", "BUF", 2024, 3)
        assert set(f) == set(SNAP_CONTINUITY_FEATURES)
        assert extractor.feature_names() == list(SNAP_CONTINUITY_FEATURES)

    def test_no_history_is_nan_not_fabricated(self, extractor, mock_db) -> None:
        # Week 1: no in-season history — every feature is honest NaN.
        mock_db.fetch_all.return_value = []
        f = extractor.extract("KC", "BUF", 2024, 1)
        assert all(math.isnan(v) for v in f.values())


class TestPointInTime:
    def test_query_is_strictly_before_the_game(self, extractor, mock_db) -> None:
        # Structural: the game's own snaps must never reach its own features.
        assert "week < %s" in sc._TEAM_SNAPS_QUERY
        assert "season = %s" in sc._TEAM_SNAPS_QUERY
        assert "offense_snaps > 0" in sc._TEAM_SNAPS_QUERY
        # Runtime: the executed SQL and params carry the same predicate.
        mock_db.fetch_all.return_value = []
        extractor.extract("KC", "BUF", 2024, 7)
        calls = mock_db.fetch_all.call_args_list
        assert len(calls) == 2
        for call, team in zip(calls, ("KC", "BUF")):
            executed_sql, params = call.args
            assert "week < %s" in executed_sql
            assert params == (team, 2024, 7)


class TestContinuityValues:
    def test_overlap_continuity_hand_computed(self, extractor, mock_db) -> None:
        mock_db.fetch_all.side_effect = [_HOME_ROWS, _AWAY_ROWS]
        f = extractor.extract("KC", "BUF", 2024, 3)
        # last wk2 {A:65,B:65,E:65,D:30}=225 vs prev wk1 {A:60,B:60,C:60,D:50}=230
        # shared = 60+60+0+30 = 150; denom = max(225, 230) = 230.
        assert f["home_snap_continuity"] == pytest.approx(150 / 230)
        # OL only: wk2 {B:65,E:65}=130 vs wk1 {B:60,C:60}=120 → 60/130.
        assert f["home_ol_continuity"] == pytest.approx(60 / 130)
        assert f["home_qb_starts_continuity"] == 2.0
        # Away had no OL rows at all → OL continuity is 0-denominator NaN.
        assert f["away_snap_continuity"] == pytest.approx(1.0)
        assert math.isnan(f["away_ol_continuity"])
        assert f["away_qb_starts_continuity"] == 2.0

    def test_qb_change_resets_streak(self, extractor, mock_db) -> None:
        rows = [
            (1, "QB-A", "QB", 60),
            (2, "QB-A", "QB", 62),
            (3, "QB-Z", "QB", 58),  # backup takes over
        ]
        mock_db.fetch_all.side_effect = [rows, []]
        f = extractor.extract("KC", "BUF", 2024, 4)
        assert f["home_qb_starts_continuity"] == 1.0

    def test_top_snap_qb_wins_within_week(self, extractor, mock_db) -> None:
        # Mid-game injury week: starter 40 snaps, backup 25 — the week's
        # "starter" is the top snap earner, and the next week's 60-snap
        # backup makes it a 1-game streak.
        rows = [
            (1, "QB-A", "QB", 40),
            (1, "QB-Z", "QB", 25),
            (2, "QB-Z", "QB", 60),
        ]
        mock_db.fetch_all.side_effect = [rows, []]
        f = extractor.extract("KC", "BUF", 2024, 3)
        assert f["home_qb_starts_continuity"] == 1.0

    def test_single_prior_game_continuity_nan_but_streak_one(self, extractor, mock_db) -> None:
        # Week 2: only one completed game — overlap needs two, streak is 1.
        rows = [(1, "QB-A", "QB", 60), (1, "T-B", "T", 60)]
        mock_db.fetch_all.side_effect = [rows, []]
        f = extractor.extract("KC", "BUF", 2024, 2)
        assert math.isnan(f["home_snap_continuity"])
        assert math.isnan(f["home_ol_continuity"])
        assert f["home_qb_starts_continuity"] == 1.0

    def test_qb_snap_tie_breaks_deterministically(self, extractor, mock_db) -> None:
        # Panel finding (6-leg consensus): within-week row order is
        # DB-dependent, so a snap tie must resolve by pfr_player_id — the
        # SAME winner regardless of which row arrives first.
        tie_rows = [
            (1, "QB-B", "QB", 30),
            (1, "QB-A", "QB", 30),
            (2, "QB-A", "QB", 60),
        ]
        mock_db.fetch_all.side_effect = [tie_rows, list(reversed(tie_rows))]
        f = extractor.extract("KC", "BUF", 2024, 3)
        # QB-A wins the wk1 tie both times → streak 2 on both sides.
        assert f["home_qb_starts_continuity"] == 2.0
        assert f["away_qb_starts_continuity"] == 2.0

    def test_ol_missing_one_week_is_nan_not_zero(self, extractor, mock_db) -> None:
        # Panel finding: an empty OL week means MISSING position data, not
        # total churn — 0.0 would be a fabricated max-churn signal.
        rows = [
            (1, "QB-A", "QB", 60),  # wk1 has no OL rows
            (2, "QB-A", "QB", 60),
            (2, "T-B", "T", 60),
        ]
        mock_db.fetch_all.side_effect = [rows, []]
        f = extractor.extract("KC", "BUF", 2024, 3)
        assert math.isnan(f["home_ol_continuity"])
        # Overall usage overlap is real data: 60 shared / max(120, 60).
        assert f["home_snap_continuity"] == pytest.approx(0.5)

    def test_qb_gap_breaks_streak_instead_of_bridging(self, extractor, mock_db) -> None:
        # Panel finding: a completed game with no QB row is an UNKNOWN
        # starter — it must break the streak, not be silently skipped.
        rows = [
            (1, "QB-A", "QB", 60),
            (2, "RB-R", "RB", 60),  # game played, no QB row
            (3, "QB-A", "QB", 60),
        ]
        mock_db.fetch_all.side_effect = [rows, []]
        f = extractor.extract("KC", "BUF", 2024, 4)
        assert f["home_qb_starts_continuity"] == 1.0

    def test_unknown_current_starter_is_nan(self, extractor, mock_db) -> None:
        # Most recent game has no QB row: the current starter is unknown,
        # so the streak is honest NaN, not a count anchored to a stale QB.
        rows = [
            (1, "QB-A", "QB", 60),
            (2, "RB-R", "RB", 60),  # most recent game, no QB row
        ]
        mock_db.fetch_all.side_effect = [rows, []]
        f = extractor.extract("KC", "BUF", 2024, 3)
        assert math.isnan(f["home_qb_starts_continuity"])

    def test_identical_lineups_are_perfect_continuity(self, extractor, mock_db) -> None:
        rows = [
            (1, "QB-A", "QB", 60),
            (1, "T-B", "T", 60),
            (2, "QB-A", "QB", 60),
            (2, "T-B", "T", 60),
        ]
        mock_db.fetch_all.side_effect = [rows, []]
        f = extractor.extract("KC", "BUF", 2024, 3)
        assert f["home_snap_continuity"] == pytest.approx(1.0)
        assert f["home_ol_continuity"] == pytest.approx(1.0)


class TestFailSoft:
    def test_db_error_yields_all_nan(self, extractor, mock_db) -> None:
        mock_db.fetch_all.side_effect = RuntimeError("db down")
        f = extractor.extract("KC", "BUF", 2024, 5)
        assert set(f) == set(SNAP_CONTINUITY_FEATURES)
        assert all(math.isnan(v) for v in f.values())

    def test_one_side_failing_keeps_the_other(self, extractor, mock_db) -> None:
        mock_db.fetch_all.side_effect = [RuntimeError("db down"), _AWAY_ROWS]
        f = extractor.extract("KC", "BUF", 2024, 3)
        assert math.isnan(f["home_snap_continuity"])
        assert f["away_qb_starts_continuity"] == 2.0
