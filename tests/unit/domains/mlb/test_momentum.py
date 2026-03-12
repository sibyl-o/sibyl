"""Tests for MLB MomentumFeatureExtractor."""

from __future__ import annotations

import math
from datetime import date, timedelta

import pandas as pd
import pytest

from sibyl.domains.mlb.features.momentum import _PYTH_EXP, MomentumFeatureExtractor


def _g(game_date: date, season: int = 2025) -> dict:
    """Convenience factory for a NYY-vs-BOS game dict."""
    return {
        "home_team": "NYY",
        "away_team": "BOS",
        "season": season,
        "game_date": game_date,
    }


def _make_game_row(
    game_date: date,
    home_team: str,
    away_team: str,
    home_score: int,
    away_score: int,
    season: int = 2025,
) -> dict:
    return {
        "season": season,
        "game_date": game_date,
        "home_team": home_team,
        "away_team": away_team,
        "home_score": home_score,
        "away_score": away_score,
        "status": "Final",
    }


@pytest.fixture()
def base_date() -> date:
    return date(2025, 7, 1)


@pytest.fixture()
def streak_games_df(base_date) -> pd.DataFrame:
    """NYY wins 5 straight home games then loses 2 away games."""
    rows = []
    # 5 home wins
    for i in range(5):
        rows.append(
            _make_game_row(
                base_date - timedelta(days=10 - i),
                "NYY",
                "BOS",
                5,
                3,
            )
        )
    # 2 road losses (NYY is away team and loses)
    for i in range(2):
        rows.append(
            _make_game_row(
                base_date - timedelta(days=4 - i),
                "BOS",
                "NYY",
                6,
                2,
            )
        )
    return pd.DataFrame(rows)


@pytest.fixture()
def sample_game(base_date) -> dict:
    return {
        "home_team": "NYY",
        "away_team": "BOS",
        "season": 2025,
        "game_date": base_date,
    }


class TestMomentumFeatureExtractor:
    def test_feature_names_complete(self, sample_game):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, games_df=None)
        expected = {
            "home_win_streak",
            "away_win_streak",
            "home_run_diff_7g",
            "away_run_diff_7g",
            "home_run_diff_14g",
            "away_run_diff_14g",
            "home_pythagorean_wpct",
            "away_pythagorean_wpct",
            "home_pythagorean_luck",
            "away_pythagorean_luck",
            "home_scoring_trend_7g",
            "away_scoring_trend_7g",
        }
        assert set(features.keys()) == expected

    def test_win_streak_all_wins(self):
        """Team that wins 5 in a row has streak = +5."""
        rows = [_make_game_row(date(2025, 6, i + 1), "NYY", "BOS", 5, 3) for i in range(5)]
        df = pd.DataFrame(rows)
        game = _g(date(2025, 7, 1))
        ext = MomentumFeatureExtractor()
        features = ext.extract(game, df)
        assert features["home_win_streak"] == 5.0

    def test_win_streak_all_losses(self):
        """Team on 3-game skid has streak = -3."""
        rows = [_make_game_row(date(2025, 6, i + 1), "BOS", "NYY", 5, 3) for i in range(3)]
        df = pd.DataFrame(rows)
        game = _g(date(2025, 7, 1))
        ext = MomentumFeatureExtractor()
        features = ext.extract(game, df)
        assert features["home_win_streak"] == -3.0

    def test_win_streak_mixed(self, streak_games_df, sample_game):
        """5 wins then 2 losses → current streak = -2."""
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, streak_games_df)
        assert features["home_win_streak"] == -2.0

    def test_run_diff_7g(self):
        """Run differential over last 7 games."""
        rows = []
        for i in range(10):
            rows.append(_make_game_row(date(2025, 6, i + 1), "NYY", "BOS", 5, 3))
        df = pd.DataFrame(rows)
        ext = MomentumFeatureExtractor()
        features = ext.extract(_g(date(2025, 7, 1)), df)
        # Last 7 games: each game NYY scores 5, allows 3 → diff = +2 each → +14 total
        assert features["home_run_diff_7g"] == pytest.approx(14.0)

    def test_run_diff_14g(self):
        rows = []
        for i in range(14):
            rows.append(_make_game_row(date(2025, 6, i + 1), "NYY", "BOS", 4, 2))
        df = pd.DataFrame(rows)
        ext = MomentumFeatureExtractor()
        features = ext.extract(_g(date(2025, 7, 1)), df)
        assert features["home_run_diff_14g"] == pytest.approx(28.0)

    def test_pythagorean_wpct(self):
        """Known RS/RA produces correct Pythagorean win%."""
        # NYY: 5 RS, 3 RA per game for 20 games
        rows = [_make_game_row(date(2025, 4, i + 1), "NYY", "BOS", 5, 3) for i in range(20)]
        df = pd.DataFrame(rows)
        ext = MomentumFeatureExtractor()
        features = ext.extract(_g(date(2025, 7, 1)), df)
        rs = 100.0
        ra = 60.0
        expected_pyth = (rs**_PYTH_EXP) / (rs**_PYTH_EXP + ra**_PYTH_EXP)
        assert features["home_pythagorean_wpct"] == pytest.approx(expected_pyth, rel=1e-4)

    def test_pythagorean_luck_positive(self):
        """Actual W% > Pythagorean → positive luck."""
        # NYY goes 20-0 (perfect) but RS=RA (should be ~0.5 pyth)
        rows = [_make_game_row(date(2025, 4, i + 1), "NYY", "BOS", 5, 4) for i in range(20)]
        df = pd.DataFrame(rows)
        ext = MomentumFeatureExtractor()
        features = ext.extract(_g(date(2025, 7, 1)), df)
        # Actual win% = 1.0, Pythagorean < 1.0 → luck > 0
        assert features["home_pythagorean_luck"] > 0

    def test_scoring_trend_increasing(self):
        """Rising run production → positive slope."""
        rows = [_make_game_row(date(2025, 6, i + 1), "NYY", "BOS", i + 1, 3) for i in range(7)]
        df = pd.DataFrame(rows)
        ext = MomentumFeatureExtractor()
        features = ext.extract(_g(date(2025, 7, 1)), df)
        assert features["home_scoring_trend_7g"] > 0

    def test_scoring_trend_flat(self):
        """Constant run production → slope near 0."""
        rows = [_make_game_row(date(2025, 6, i + 1), "NYY", "BOS", 5, 3) for i in range(7)]
        df = pd.DataFrame(rows)
        ext = MomentumFeatureExtractor()
        features = ext.extract(_g(date(2025, 7, 1)), df)
        assert features["home_scoring_trend_7g"] == pytest.approx(0.0, abs=1e-9)

    def test_empty_games_df_returns_nan(self, sample_game):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_none_games_df_returns_nan(self, sample_game):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_season_isolation(self):
        """Games from a different season are not counted."""
        rows = [
            _make_game_row(date(2024, 6, i + 1), "NYY", "BOS", 5, 3, season=2024) for i in range(10)
        ]
        df = pd.DataFrame(rows)
        ext = MomentumFeatureExtractor()
        features = ext.extract(_g(date(2025, 7, 1)), df)
        # No 2025 games → all NaN
        for key in ("home_win_streak", "home_run_diff_7g", "home_pythagorean_wpct"):
            assert features[key] is None or math.isnan(features[key])
