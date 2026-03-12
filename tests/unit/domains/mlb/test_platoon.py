"""Tests for MLB PlatoonFeatureExtractor."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from sibyl.domains.mlb.features.platoon import PlatoonFeatureExtractor


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "NYY",
        "away_team": "BOS",
        "season": 2025,
        "home_starter_id": 100,
        "away_starter_id": 200,
    }


@pytest.fixture()
def rosters_df() -> pd.DataFrame:
    """Roster with starters + 4 active home batters (2L, 1R, 1S)."""
    return pd.DataFrame(
        {
            "season": [2025] * 8,
            "team": ["NYY", "NYY", "NYY", "NYY", "NYY", "BOS", "BOS", "BOS"],
            "player_id": [100, 1, 2, 3, 4, 200, 5, 6],
            "full_name": ["SP1", "B1", "B2", "B3", "B4", "SP2", "B5", "B6"],
            "position": ["SP", "1B", "SS", "CF", "3B", "SP", "LF", "2B"],
            "bats": ["R", "L", "R", "L", "S", "L", "R", "R"],
            "throws": ["R", "R", "R", "L", "R", "L", "R", "R"],
            "status": ["Active"] * 8,
        }
    )


class TestPlatoonFeatureExtractor:
    def test_basic_extraction_returns_all_features(self, sample_game, rosters_df):
        ext = PlatoonFeatureExtractor()
        features = ext.extract(sample_game, rosters_df)
        assert set(features.keys()) == {
            "home_starter_throws",
            "away_starter_throws",
            "home_lineup_lhb_pct",
            "platoon_advantage",
        }
        # No NaN when data is complete
        for name, val in features.items():
            assert not math.isnan(val), f"{name} should not be NaN"

    def test_right_handed_starter_throws_1(self, sample_game, rosters_df):
        """Home starter (player 100) throws R -> 1.0."""
        ext = PlatoonFeatureExtractor()
        features = ext.extract(sample_game, rosters_df)
        assert features["home_starter_throws"] == 1.0

    def test_left_handed_starter_throws_0(self, sample_game, rosters_df):
        """Away starter (player 200) throws L -> 0.0."""
        ext = PlatoonFeatureExtractor()
        features = ext.extract(sample_game, rosters_df)
        assert features["away_starter_throws"] == 0.0

    def test_missing_starter_id_returns_nan(self, rosters_df):
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "home_starter_id": None,
            "away_starter_id": 200,
        }
        ext = PlatoonFeatureExtractor()
        features = ext.extract(game, rosters_df)
        assert math.isnan(features["home_starter_throws"])
        assert features["away_starter_throws"] == 0.0

    def test_home_lineup_lhb_pct(self, sample_game, rosters_df):
        """NYY active non-pitchers: B1(L), B2(R), B3(L), B4(S) -> 3/4 = 0.75."""
        ext = PlatoonFeatureExtractor()
        features = ext.extract(sample_game, rosters_df)
        assert features["home_lineup_lhb_pct"] == pytest.approx(0.75)

    def test_switch_hitters_counted_in_lhb_pct(self):
        """Switch hitters (S) count as LHB for platoon purposes."""
        rosters = pd.DataFrame(
            {
                "season": [2025] * 5,
                "team": ["NYY"] * 4 + ["BOS"],
                "player_id": [100, 1, 2, 3, 200],
                "full_name": ["SP1", "B1", "B2", "B3", "SP2"],
                "position": ["SP", "1B", "SS", "CF", "SP"],
                "bats": ["R", "S", "S", "R", "L"],
                "throws": ["R", "R", "R", "R", "L"],
                "status": ["Active"] * 5,
            }
        )
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = PlatoonFeatureExtractor()
        features = ext.extract(game, rosters)
        # 3 non-pitcher batters: B1(S), B2(S), B3(R) -> 2 switch / 3 total
        assert features["home_lineup_lhb_pct"] == pytest.approx(2.0 / 3.0)

    def test_platoon_advantage_positive_vs_lhp(self, sample_game, rosters_df):
        """Away starter is LHP. Home has 25% RHB -> opposite_pct = 0.25 -> adv = -0.25."""
        ext = PlatoonFeatureExtractor()
        features = ext.extract(sample_game, rosters_df)
        # Away starter throws L (0.0)
        # Home lineup LHB pct = 0.75, so RHB pct = 0.25
        # opposite_pct = 1 - 0.75 = 0.25
        # platoon_advantage = 0.25 - 0.5 = -0.25
        assert features["platoon_advantage"] == pytest.approx(-0.25)

    def test_platoon_advantage_positive_vs_rhp(self):
        """Away starter is RHP. Home has many LHB -> positive advantage."""
        rosters = pd.DataFrame(
            {
                "season": [2025] * 6,
                "team": ["NYY"] * 5 + ["BOS"],
                "player_id": [100, 1, 2, 3, 4, 200],
                "full_name": ["SP1", "B1", "B2", "B3", "B4", "SP2"],
                "position": ["SP", "1B", "SS", "CF", "3B", "SP"],
                "bats": ["R", "L", "L", "L", "R", "R"],
                "throws": ["R", "R", "R", "L", "R", "R"],
                "status": ["Active"] * 6,
            }
        )
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = PlatoonFeatureExtractor()
        features = ext.extract(game, rosters)
        # Away starter throws R (1.0)
        # Home non-pitcher batters: B1(L), B2(L), B3(L), B4(R) -> LHB pct = 0.75
        # opposite_pct (LHB vs RHP) = 0.75
        # platoon_advantage = 0.75 - 0.5 = 0.25
        assert features["platoon_advantage"] == pytest.approx(0.25)

    def test_empty_rosters_returns_all_nan(self, sample_game):
        ext = PlatoonFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for name, val in features.items():
            assert math.isnan(val), f"{name} should be NaN for empty rosters"

    def test_feature_names_returns_4_no_duplicates(self):
        ext = PlatoonFeatureExtractor()
        names = ext._feature_names()
        assert len(names) == 4
        assert len(set(names)) == 4

    def test_starter_from_different_team_found_by_player_id(self):
        """Starter traded mid-season: not on current team in season roster,
        but findable by player_id alone via the fallback."""
        rosters = pd.DataFrame(
            {
                "season": [2025, 2025, 2025],
                "team": ["NYY", "BOS", "LAD"],
                "player_id": [1, 200, 100],
                "full_name": ["B1", "SP2", "SP1"],
                "position": ["1B", "SP", "SP"],
                "bats": ["L", "L", "R"],
                "throws": ["R", "L", "R"],
                "status": ["Active", "Active", "Active"],
            }
        )
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "home_starter_id": 100,  # on LAD roster, not NYY
            "away_starter_id": 200,
        }
        ext = PlatoonFeatureExtractor()
        features = ext.extract(game, rosters)
        # Should still find player 100 via player_id match (on LAD)
        assert features["home_starter_throws"] == 1.0
        assert features["away_starter_throws"] == 0.0
