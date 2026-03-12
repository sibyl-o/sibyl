"""Tests for MLB InjuryFeatureExtractor."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from sibyl.domains.mlb.features.injuries import InjuryFeatureExtractor


@pytest.fixture()
def sample_rosters_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "season": [2025] * 6,
            "team": ["NYY", "NYY", "NYY", "BOS", "BOS", "BOS"],
            "player_id": [123, 456, 789, 111, 222, 333],
            "full_name": ["P1", "P2", "P3", "P4", "P5", "P6"],
            "position": ["SP", "RP", "1B", "SP", "RP", "3B"],
            "status": ["Active", "10-Day IL", "Active", "Active", "60-Day IL", "Active"],
        }
    )


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "NYY",
        "away_team": "BOS",
        "season": 2025,
        "home_starter_id": 123,
        "away_starter_id": 111,
    }


class TestInjuryFeatureExtractor:
    def test_il_counts(self, sample_rosters_df, sample_game):
        ext = InjuryFeatureExtractor()
        features = ext.extract(sample_game, sample_rosters_df)
        # NYY: player 456 on 10-Day IL → 1
        assert features["home_il_count"] == 1.0
        # BOS: player 222 on 60-Day IL → 1
        assert features["away_il_count"] == 1.0

    def test_il_count_diff(self, sample_rosters_df, sample_game):
        ext = InjuryFeatureExtractor()
        features = ext.extract(sample_game, sample_rosters_df)
        # away_il_count - home_il_count = 1 - 1 = 0
        assert features["il_count_diff"] == pytest.approx(0.0)

    def test_starter_healthy_active(self, sample_rosters_df, sample_game):
        ext = InjuryFeatureExtractor()
        features = ext.extract(sample_game, sample_rosters_df)
        assert features["home_starter_healthy"] == 1.0
        assert features["away_starter_healthy"] == 1.0

    def test_starter_on_il(self):
        """Starter on IL → home_starter_healthy = 0.0."""
        rosters = pd.DataFrame(
            {
                "season": [2025, 2025],
                "team": ["NYY", "BOS"],
                "player_id": [123, 111],
                "full_name": ["P1", "P2"],
                "position": ["SP", "SP"],
                "status": ["10-Day IL", "Active"],
            }
        )
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "home_starter_id": 123,
            "away_starter_id": 111,
        }
        ext = InjuryFeatureExtractor()
        features = ext.extract(game, rosters)
        assert features["home_starter_healthy"] == 0.0
        assert features["away_starter_healthy"] == 1.0

    def test_starter_not_in_roster_returns_nan(self, sample_rosters_df):
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "home_starter_id": 99999,  # not in roster
            "away_starter_id": 111,
        }
        ext = InjuryFeatureExtractor()
        features = ext.extract(game, sample_rosters_df)
        assert math.isnan(features["home_starter_healthy"])

    def test_multiple_il_players(self):
        rosters = pd.DataFrame(
            {
                "season": [2025] * 5,
                "team": ["NYY"] * 5,
                "player_id": [1, 2, 3, 4, 5],
                "full_name": [f"P{i}" for i in range(5)],
                "position": ["SP"] * 5,
                "status": ["Active", "10-Day IL", "60-Day IL", "Active", "10-Day IL"],
            }
        )
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
        }
        ext = InjuryFeatureExtractor()
        features = ext.extract(game, rosters)
        assert features["home_il_count"] == 3.0

    def test_empty_rosters_returns_nan(self, sample_game):
        ext = InjuryFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_none_rosters_returns_nan(self, sample_game):
        ext = InjuryFeatureExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_feature_names_complete(self, sample_rosters_df, sample_game):
        ext = InjuryFeatureExtractor()
        features = ext.extract(sample_game, sample_rosters_df)
        assert set(features.keys()) == {
            "home_il_count",
            "away_il_count",
            "home_starter_healthy",
            "away_starter_healthy",
            "il_count_diff",
        }

    def test_season_filtering(self, sample_game):
        """Only rosters from the matching season are considered."""
        rosters = pd.DataFrame(
            {
                "season": [2024, 2025],
                "team": ["NYY", "NYY"],
                "player_id": [456, 456],
                "full_name": ["P1", "P1"],
                "position": ["RP", "RP"],
                "status": ["10-Day IL", "Active"],
            }
        )
        ext = InjuryFeatureExtractor()
        features = ext.extract(sample_game, rosters)
        # Only 2025 roster counts; player is Active in 2025
        assert features["home_il_count"] == 0.0

    def test_il_count_diff_home_advantage(self):
        """More BOS players on IL than NYY → positive diff (home advantage)."""
        rosters = pd.DataFrame(
            {
                "season": [2025] * 4,
                "team": ["NYY", "NYY", "BOS", "BOS"],
                "player_id": [1, 2, 3, 4],
                "full_name": ["P1", "P2", "P3", "P4"],
                "position": ["SP", "RP", "SP", "RP"],
                "status": ["Active", "Active", "10-Day IL", "60-Day IL"],
            }
        )
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
        }
        ext = InjuryFeatureExtractor()
        features = ext.extract(game, rosters)
        assert features["away_il_count"] == 2.0
        assert features["home_il_count"] == 0.0
        assert features["il_count_diff"] == pytest.approx(2.0)
