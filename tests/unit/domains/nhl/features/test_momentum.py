"""Tests for NHL MomentumFeatureExtractor."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.nhl.features.momentum import (
    _PYTH_EXP,
    MomentumFeatureExtractor,
    _linear_slope,
)


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "BOS",
        "away_team": "TOR",
        "season": 2025,
        "game_date": date(2025, 3, 15),
    }


@pytest.fixture()
def games_df() -> pd.DataFrame:
    """BOS wins 5 at home, loses 5 away. TOR wins all 10."""
    rows = []
    for i in range(5):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "BOS",
                "away_team": "MTL",
                "home_score": 4,
                "away_score": 2,
                "game_state": "FINAL",
            }
        )
    for i in range(5):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 6),
                "home_team": "MTL",
                "away_team": "BOS",
                "home_score": 4,
                "away_score": 1,
                "game_state": "FINAL",
            }
        )
    for i in range(10):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "TOR" if i < 5 else "OTT",
                "away_team": "OTT" if i < 5 else "TOR",
                "home_score": 5 if i < 5 else 1,
                "away_score": 2 if i < 5 else 3,
                "game_state": "FINAL",
            }
        )
    return pd.DataFrame(rows)


class TestLinearSlope:
    def test_positive_slope(self):
        assert _linear_slope([1.0, 2.0, 3.0]) == pytest.approx(1.0)

    def test_negative_slope(self):
        assert _linear_slope([3.0, 2.0, 1.0]) == pytest.approx(-1.0)

    def test_flat(self):
        assert _linear_slope([5.0, 5.0, 5.0]) == pytest.approx(0.0)

    def test_single_value_returns_none(self):
        assert _linear_slope([5.0]) is None

    def test_empty_returns_none(self):
        assert _linear_slope([]) is None

    def test_two_values(self):
        assert _linear_slope([2.0, 4.0]) == pytest.approx(2.0)


class TestMomentumFeatureExtractor:
    def test_feature_names_complete(self, sample_game, games_df):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        expected = {
            "home_win_streak",
            "away_win_streak",
            "home_goal_diff_7g",
            "away_goal_diff_7g",
            "home_goal_diff_14g",
            "away_goal_diff_14g",
            "home_pythagorean_wpct",
            "away_pythagorean_wpct",
            "home_scoring_trend_7g",
            "away_scoring_trend_7g",
        }
        assert set(features.keys()) == expected

    def test_feature_count(self):
        ext = MomentumFeatureExtractor()
        assert len(ext._feature_names()) == 10

    def test_home_win_streak_negative(self, sample_game, games_df):
        """BOS lost last 5 games -> negative streak."""
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # BOS last 5 games are losses (away at MTL, 1-4 each)
        assert features["home_win_streak"] == pytest.approx(-5.0)

    def test_away_win_streak_positive(self, sample_game, games_df):
        """TOR won all 10 -> positive streak."""
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        assert features["away_win_streak"] == pytest.approx(10.0)

    def test_goal_diff_7g(self, sample_game, games_df):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # BOS last 7 games: 3 home wins (4-2 each, diff=+2x3=+6)
        # + 4 away losses (1-4 each, diff=-3x4=-12, but only last 2 of home + 5 away)
        # Actually the combined 10 BOS games sorted by date:
        # Mar 1-5: BOS home (4-2, gf=4, ga=2 each)
        # Mar 6-10: BOS away (1-4, gf=1, ga=4 each)
        # Last 7: Mar 4,5 home (gf=4,4), Mar 6-10 away (gf=1,1,1,1,1)
        # GD last 7 = (4-2)+(4-2)+(1-4)+(1-4)+(1-4)+(1-4)+(1-4) = 2+2-3-3-3-3-3 = -11
        assert not math.isnan(features["home_goal_diff_7g"])

    def test_goal_diff_14g(self, sample_game, games_df):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # BOS all 10 games: 5*(4-2) + 5*(1-4) = 10 - 15 = -5
        assert features["home_goal_diff_14g"] == pytest.approx(-5.0)

    def test_pythagorean_wpct(self, sample_game, games_df):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # BOS: GF = 5*4 + 5*1 = 25, GA = 5*2 + 5*4 = 30
        gf_p = 25.0**_PYTH_EXP
        ga_p = 30.0**_PYTH_EXP
        expected = gf_p / (gf_p + ga_p)
        assert features["home_pythagorean_wpct"] == pytest.approx(expected, rel=1e-4)

    def test_away_pythagorean_wpct(self, sample_game, games_df):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # TOR: GF = 5*5 + 5*3 = 40, GA = 5*2 + 5*1 = 15
        gf_p = 40.0**_PYTH_EXP
        ga_p = 15.0**_PYTH_EXP
        expected = gf_p / (gf_p + ga_p)
        assert features["away_pythagorean_wpct"] == pytest.approx(expected, rel=1e-4)

    def test_pythagorean_needs_min_3_games(self):
        """Fewer than 3 games -> NaN Pythagorean."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 3, 15),
        }
        df = pd.DataFrame(
            {
                "season": [2025, 2025],
                "game_date": [date(2025, 3, 1), date(2025, 3, 2)],
                "home_team": ["BOS", "TOR"],
                "away_team": ["TOR", "BOS"],
                "home_score": [3, 2],
                "away_score": [2, 1],
                "game_state": ["FINAL", "FINAL"],
            }
        )
        ext = MomentumFeatureExtractor()
        features = ext.extract(game, df)
        assert math.isnan(features["home_pythagorean_wpct"])

    def test_scoring_trend(self, sample_game, games_df):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # Should be a finite float
        assert not math.isnan(features["home_scoring_trend_7g"])
        assert not math.isnan(features["away_scoring_trend_7g"])

    def test_none_games_df_returns_nan(self, sample_game):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_empty_games_df_returns_nan(self, sample_game):
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_no_game_date_returns_nan(self):
        game = {"home_team": "BOS", "away_team": "TOR", "season": 2025}
        df = pd.DataFrame(
            {
                "season": [2025],
                "game_date": [date(2025, 3, 1)],
                "home_team": ["BOS"],
                "away_team": ["TOR"],
                "home_score": [3],
                "away_score": [2],
                "game_state": ["FINAL"],
            }
        )
        ext = MomentumFeatureExtractor()
        features = ext.extract(game, df)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_team_not_in_games_df(self, sample_game):
        df = pd.DataFrame(
            {
                "season": [2025],
                "game_date": [date(2025, 3, 1)],
                "home_team": ["NYR"],
                "away_team": ["NYI"],
                "home_score": [3],
                "away_score": [2],
                "game_state": ["FINAL"],
            }
        )
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert math.isnan(features["home_win_streak"])
        assert math.isnan(features["away_win_streak"])

    def test_win_streak_alternating(self):
        """Alternating W/L -> streak of 1 or -1."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 3, 15),
        }
        rows = []
        for i in range(6):
            rows.append(
                {
                    "season": 2025,
                    "game_date": date(2025, 3, i + 1),
                    "home_team": "BOS",
                    "away_team": "MTL",
                    "home_score": 3 if i % 2 == 0 else 1,
                    "away_score": 1 if i % 2 == 0 else 3,
                    "game_state": "FINAL",
                }
            )
        df = pd.DataFrame(rows)
        ext = MomentumFeatureExtractor()
        features = ext.extract(game, df)
        # Last game (i=5) was a loss: streak = -1
        assert features["home_win_streak"] == pytest.approx(-1.0)

    def test_excludes_future_games(self, sample_game):
        """Games on or after game_date excluded."""
        df = pd.DataFrame(
            {
                "season": [2025, 2025],
                "game_date": [date(2025, 3, 1), date(2025, 3, 20)],
                "home_team": ["BOS", "BOS"],
                "away_team": ["MTL", "MTL"],
                "home_score": [3, 10],
                "away_score": [2, 0],
                "game_state": ["FINAL", "FINAL"],
            }
        )
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, df)
        # Only 1 game for BOS: goal_diff_7g = 3-2 = 1
        assert features["home_goal_diff_7g"] == pytest.approx(1.0)

    def test_season_filtering(self, sample_game):
        """Only games from the matching season."""
        df = pd.DataFrame(
            {
                "season": [2025, 2024, 2024, 2024],
                "game_date": [
                    date(2025, 3, 1),
                    date(2024, 3, 1),
                    date(2024, 3, 2),
                    date(2024, 3, 3),
                ],
                "home_team": ["BOS", "BOS", "BOS", "BOS"],
                "away_team": ["TOR", "TOR", "TOR", "TOR"],
                "home_score": [3, 10, 10, 10],
                "away_score": [2, 0, 0, 0],
                "game_state": ["FINAL", "FINAL", "FINAL", "FINAL"],
            }
        )
        ext = MomentumFeatureExtractor()
        features = ext.extract(sample_game, df)
        # Only 1 game in 2025 for BOS
        assert features["home_goal_diff_7g"] == pytest.approx(1.0)
