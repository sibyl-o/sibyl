"""Tests for NHL MarketFeatureExtractor."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from sibyl.domains.nhl.features.market import (
    MarketFeatureExtractor,
    _american_to_prob,
)


@pytest.fixture()
def sample_game() -> dict:
    return {
        "game_id": "2025020100",
        "home_team": "BOS",
        "away_team": "TOR",
        "season": 2025,
    }


@pytest.fixture()
def odds_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "game_id": ["2025020100"],
            "home_team": ["BOS"],
            "away_team": ["TOR"],
            "season": [2025],
            "open_ml": [-150.0],
            "current_ml": [-160.0],
            "open_total": [6.0],
            "current_total": [5.5],
        }
    )


class TestAmericanToProb:
    def test_negative_odds(self):
        # -150: prob = 150 / (150 + 100) = 0.6
        assert _american_to_prob(-150.0) == pytest.approx(0.6)

    def test_positive_odds(self):
        # +130: prob = 100 / (130 + 100) = 100/230
        assert _american_to_prob(130.0) == pytest.approx(100.0 / 230.0)

    def test_even_money_positive(self):
        # +100: prob = 100/200 = 0.5
        assert _american_to_prob(100.0) == pytest.approx(0.5)

    def test_even_money_negative(self):
        # -100: prob = 100/200 = 0.5
        assert _american_to_prob(-100.0) == pytest.approx(0.5)

    def test_heavy_favourite(self):
        # -300: prob = 300/400 = 0.75
        assert _american_to_prob(-300.0) == pytest.approx(0.75)

    def test_heavy_underdog(self):
        # +300: prob = 100/400 = 0.25
        assert _american_to_prob(300.0) == pytest.approx(0.25)

    def test_zero_returns_none(self):
        assert _american_to_prob(0.0) is None

    def test_extreme_negative(self):
        # -10000: prob ~= 0.9901
        result = _american_to_prob(-10000.0)
        assert result == pytest.approx(10000.0 / 10100.0, rel=1e-4)


class TestMarketFeatureExtractor:
    def test_feature_names_complete(self, sample_game, odds_df):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, odds_df)
        expected = {
            "opening_line",
            "current_line",
            "line_movement",
            "line_movement_pct",
            "opening_total",
            "current_total",
            "total_movement",
            "implied_home_prob",
        }
        assert set(features.keys()) == expected

    def test_feature_count(self):
        ext = MarketFeatureExtractor()
        assert len(ext._feature_names()) == 8

    def test_opening_line(self, sample_game, odds_df):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, odds_df)
        assert features["opening_line"] == pytest.approx(-150.0)

    def test_current_line(self, sample_game, odds_df):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, odds_df)
        assert features["current_line"] == pytest.approx(-160.0)

    def test_line_movement(self, sample_game, odds_df):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, odds_df)
        # -160 - (-150) = -10
        assert features["line_movement"] == pytest.approx(-10.0)

    def test_line_movement_pct(self, sample_game, odds_df):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, odds_df)
        # (-160 - (-150)) / abs(-150) = -10/150
        expected = -10.0 / 150.0
        assert features["line_movement_pct"] == pytest.approx(expected, rel=1e-4)

    def test_opening_total(self, sample_game, odds_df):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, odds_df)
        assert features["opening_total"] == pytest.approx(6.0)

    def test_current_total(self, sample_game, odds_df):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, odds_df)
        assert features["current_total"] == pytest.approx(5.5)

    def test_total_movement(self, sample_game, odds_df):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, odds_df)
        # 5.5 - 6.0 = -0.5
        assert features["total_movement"] == pytest.approx(-0.5)

    def test_implied_home_prob(self, sample_game, odds_df):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, odds_df)
        # -160: prob = 160/260
        expected = 160.0 / 260.0
        assert features["implied_home_prob"] == pytest.approx(expected, rel=1e-4)

    def test_none_odds_df_returns_nan(self, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_empty_odds_df_returns_nan(self, sample_game):
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_game_not_in_odds_df(self, odds_df):
        """Game ID not in odds_df -> NaN features."""
        game = {
            "game_id": "9999999999",
            "home_team": "NYR",
            "away_team": "NYI",
            "season": 2025,
        }
        ext = MarketFeatureExtractor()
        features = ext.extract(game, odds_df)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_fallback_to_team_matching(self, sample_game):
        """When no game_id column, falls back to team + season match."""
        df = pd.DataFrame(
            {
                "home_team": ["BOS"],
                "away_team": ["TOR"],
                "season": [2025],
                "open_ml": [-140.0],
                "current_ml": [-145.0],
                "open_total": [6.5],
                "current_total": [6.5],
            }
        )
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert features["opening_line"] == pytest.approx(-140.0)
        assert features["current_line"] == pytest.approx(-145.0)

    def test_missing_columns_partial_nan(self, sample_game):
        """Missing some columns -> those features NaN, others populated."""
        df = pd.DataFrame(
            {
                "game_id": ["2025020100"],
                "open_ml": [-150.0],
                "current_ml": [-160.0],
                # No total columns
            }
        )
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert features["opening_line"] == pytest.approx(-150.0)
        assert math.isnan(features["opening_total"])
        assert math.isnan(features["total_movement"])

    def test_zero_opening_line_no_movement_pct(self, sample_game):
        """open_ml == 0 -> no implied prob (returns None -> NaN)."""
        df = pd.DataFrame(
            {
                "game_id": ["2025020100"],
                "open_ml": [0.0],
                "current_ml": [-150.0],
                "open_total": [6.0],
                "current_total": [6.0],
            }
        )
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, df)
        # line_movement computed, but movement_pct uses abs(open_ml) as denom
        # Since open_ml != 0 in terms of line_movement_pct check: open_ml=0
        # but line_movement = -150 - 0 = -150. movement_pct = -150/0 -> skipped
        # Actually the code checks `if open_ml != 0` for movement_pct
        assert math.isnan(features["line_movement_pct"])

    def test_positive_home_underdog(self, sample_game):
        """Home underdog with positive odds."""
        df = pd.DataFrame(
            {
                "game_id": ["2025020100"],
                "open_ml": [130.0],
                "current_ml": [140.0],
                "open_total": [5.5],
                "current_total": [5.5],
            }
        )
        ext = MarketFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert features["opening_line"] == pytest.approx(130.0)
        assert features["implied_home_prob"] == pytest.approx(100.0 / 240.0, rel=1e-4)
        assert features["total_movement"] == pytest.approx(0.0)
