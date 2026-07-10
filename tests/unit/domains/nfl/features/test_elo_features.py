"""Tests for the Elo game-feature extractor (v5).

Contract: pregame ratings from a PIT walk-forward over completed games
strictly before (season, week); the futures EloRatings is the single source
of rating math (no reimplementation here — expectations are computed through
the same class, asserting the extractor's REPLAY discipline, not the
arithmetic).
"""

from __future__ import annotations

import math
from unittest.mock import MagicMock

import pytest

from sibyl.domains.nfl.features import elo_features as ef
from sibyl.domains.nfl.features.elo_features import ELO_FEATURES, EloFeatureExtractor
from sibyl.domains.nfl.futures.ratings import (
    DEFAULT_RATING,
    HOME_ADVANTAGE,
    EloRatings,
    GameResult,
)


@pytest.fixture
def mock_db() -> MagicMock:
    return MagicMock()


@pytest.fixture
def extractor(mock_db: MagicMock) -> EloFeatureExtractor:
    return EloFeatureExtractor(mock_db)


# (season, week, home, away, home_score, away_score, game_type)
_ROWS_ONE_SEASON = [
    (2024, 1, "KC", "BUF", 27, 20, "REG"),
    (2024, 2, "BUF", "KC", 31, 17, "REG"),
]


class TestContract:
    def test_exact_feature_keys(self, extractor, mock_db) -> None:
        mock_db.fetch_all.return_value = _ROWS_ONE_SEASON
        f = extractor.extract("KC", "BUF", 2024, 3)
        assert set(f) == set(ELO_FEATURES)
        assert extractor.feature_names() == list(ELO_FEATURES)

    def test_no_history_uses_default_prior_not_nan(self, extractor, mock_db) -> None:
        # 1500 is a real prior, not an absence.
        mock_db.fetch_all.return_value = []
        f = extractor.extract("KC", "BUF", 2020, 1)
        assert f["elo_home"] == DEFAULT_RATING
        assert f["elo_away"] == DEFAULT_RATING
        assert f["elo_diff"] == 0.0
        # Equal ratings: the diff excludes HFA but win prob includes it.
        assert f["elo_win_prob_home"] > 0.5
        assert f["elo_expected_spread"] == pytest.approx(HOME_ADVANTAGE / 25.0)


class TestReplayDiscipline:
    def test_matches_direct_eloratings_replay(self, extractor, mock_db) -> None:
        mock_db.fetch_all.return_value = _ROWS_ONE_SEASON
        f = extractor.extract("KC", "BUF", 2024, 3)

        expected = EloRatings()
        expected.process_season(
            [
                GameResult("KC", "BUF", 27, 20, "REG"),
                GameResult("BUF", "KC", 31, 17, "REG"),
            ],
            season=2024,
        )
        assert f["elo_home"] == pytest.approx(expected.get_rating("KC"))
        assert f["elo_away"] == pytest.approx(expected.get_rating("BUF"))
        assert f["elo_diff"] == pytest.approx(
            expected.get_rating("KC") - expected.get_rating("BUF")
        )

    def test_season_boundary_applies_regression(self, extractor, mock_db) -> None:
        rows = [
            (2023, 1, "KC", "BUF", 27, 20, "REG"),
            (2024, 1, "BUF", "KC", 31, 17, "REG"),
        ]
        mock_db.fetch_all.return_value = rows
        f = extractor.extract("KC", "BUF", 2024, 2)

        expected = EloRatings()
        expected.process_season([GameResult("KC", "BUF", 27, 20, "REG")], season=2023)
        expected.process_season([GameResult("BUF", "KC", 31, 17, "REG")], season=2024)
        assert f["elo_home"] == pytest.approx(expected.get_rating("KC"))
        assert f["elo_away"] == pytest.approx(expected.get_rating("BUF"))

    def test_query_is_strictly_before_the_game(self, extractor, mock_db) -> None:
        # PIT guard, structural + runtime: a game's own result must never
        # reach its own features.
        assert "week < %s" in ef._COMPLETED_GAMES_QUERY
        assert "season < %s" in ef._COMPLETED_GAMES_QUERY
        mock_db.fetch_all.return_value = []
        extractor.extract("KC", "BUF", 2024, 7)
        executed_sql, params = mock_db.fetch_all.call_args.args
        assert "week < %s" in executed_sql
        assert params == (2024, 2024, 7)

    def test_replay_order_is_deterministic_and_preseason_free(self) -> None:
        # Sequential Elo updates make within-week order load-bearing:
        # kickoff + game_id tiebreakers pin it (Postgres guarantees nothing
        # beyond the explicit ORDER BY). Preseason exhibition results must
        # never reach ratings.
        q = ef._COMPLETED_GAMES_QUERY
        assert "ORDER BY season, week, kickoff, game_id" in q
        assert "!= 'PRE'" in q

    def test_snapshot_cache_hits_db_once_per_asof_point(self, extractor, mock_db) -> None:
        mock_db.fetch_all.return_value = _ROWS_ONE_SEASON
        extractor.extract("KC", "BUF", 2024, 3)
        extractor.extract("BUF", "KC", 2024, 3)  # same as-of point, other game
        assert mock_db.fetch_all.call_count == 1
        extractor.extract("KC", "BUF", 2024, 4)  # new as-of point
        assert mock_db.fetch_all.call_count == 2


class TestFailSoft:
    def test_db_failure_degrades_to_nan(self, extractor, mock_db) -> None:
        mock_db.fetch_all.side_effect = RuntimeError("db down")
        f = extractor.extract("KC", "BUF", 2024, 3)
        assert set(f) == set(ELO_FEATURES)
        assert all(math.isnan(v) for v in f.values())
