"""Tests for MLB MarketFeatureExtractor."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from sibyl.domains.mlb.features.market import MarketFeatureExtractor, _american_to_prob


class TestAmericanToProb:
    def test_negative_odds(self):
        # -150 → 150/250 = 0.60
        assert _american_to_prob(-150) == pytest.approx(150 / 250)

    def test_positive_odds(self):
        # +130 → 100/230
        assert _american_to_prob(130) == pytest.approx(100 / 230)

    def test_even_odds(self):
        # +100 → 100/200 = 0.50
        assert _american_to_prob(100) == pytest.approx(0.5)

    def test_zero_odds(self):
        assert _american_to_prob(0) is None


@pytest.fixture()
def sample_odds_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "game_id": [1001],
            "home_team": ["NYY"],
            "away_team": ["BOS"],
            "season": [2025],
            "open_ml": [-130.0],
            "current_ml": [-150.0],
            "open_total": [8.5],
            "current_total": [9.0],
        }
    )


@pytest.fixture()
def sample_game() -> dict:
    return {
        "game_id": 1001,
        "home_team": "NYY",
        "away_team": "BOS",
        "season": 2025,
    }


class TestMarketFeatureExtractor:
    def test_feature_names_complete(self, sample_odds_df, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, sample_odds_df)
        assert set(features.keys()) == {
            "opening_line",
            "current_line",
            "line_movement",
            "line_movement_pct",
            "opening_total",
            "current_total",
            "total_movement",
            "implied_home_prob",
        }

    def test_opening_line(self, sample_odds_df, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, sample_odds_df)
        assert features["opening_line"] == pytest.approx(-130.0)

    def test_current_line(self, sample_odds_df, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, sample_odds_df)
        assert features["current_line"] == pytest.approx(-150.0)

    def test_line_movement(self, sample_odds_df, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, sample_odds_df)
        # current - opening = -150 - (-130) = -20
        assert features["line_movement"] == pytest.approx(-20.0)

    def test_line_movement_pct(self, sample_odds_df, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, sample_odds_df)
        # -20 / |-130| = -20/130
        assert features["line_movement_pct"] == pytest.approx(-20 / 130)

    def test_opening_total(self, sample_odds_df, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, sample_odds_df)
        assert features["opening_total"] == pytest.approx(8.5)

    def test_current_total(self, sample_odds_df, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, sample_odds_df)
        assert features["current_total"] == pytest.approx(9.0)

    def test_total_movement(self, sample_odds_df, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, sample_odds_df)
        assert features["total_movement"] == pytest.approx(0.5)

    def test_implied_home_prob(self, sample_odds_df, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, sample_odds_df)
        # -150 → 150/250 = 0.60
        assert features["implied_home_prob"] == pytest.approx(150 / 250)

    def test_none_odds_df_returns_all_nan(self, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_empty_odds_df_returns_all_nan(self, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_fallback_matching_by_team(self):
        """When game_id is absent, match by home_team + away_team + season."""
        odds = pd.DataFrame(
            {
                "home_team": ["NYY"],
                "away_team": ["BOS"],
                "season": [2025],
                "open_ml": [-110.0],
                "current_ml": [-115.0],
                "open_total": [8.0],
                "current_total": [8.0],
            }
        )
        game = {"home_team": "NYY", "away_team": "BOS", "season": 2025}
        ext = MarketFeatureExtractor()
        features = ext.extract(game, odds)
        assert features["opening_line"] == pytest.approx(-110.0)

    def test_game_not_in_odds_returns_nan(self, sample_game):
        odds = pd.DataFrame(
            {
                "game_id": [9999],
                "home_team": ["LAD"],
                "away_team": ["SFG"],
                "season": [2025],
                "open_ml": [-120.0],
                "current_ml": [-125.0],
                "open_total": [8.5],
                "current_total": [8.5],
            }
        )
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, odds)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_positive_moneyline_implied_prob(self):
        odds = pd.DataFrame(
            {
                "game_id": [1],
                "open_ml": [130.0],
                "current_ml": [120.0],
                "open_total": [9.0],
                "current_total": [9.0],
            }
        )
        game = {"game_id": 1}
        ext = MarketFeatureExtractor()
        features = ext.extract(game, odds)
        # current +120 → 100/220
        assert features["implied_home_prob"] == pytest.approx(100 / 220)
