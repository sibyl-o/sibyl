"""Tests for MLB BattingFeatureExtractor."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from sibyl.domains.mlb.features.batting import BattingFeatureExtractor


@pytest.fixture()
def sample_batting_df() -> pd.DataFrame:
    # 3 NYY batters + 2 BOS batters (all >= 50 PA)
    return pd.DataFrame(
        {
            "player_id": [1, 2, 3, 4, 5],
            "team": ["NYY", "NYY", "NYY", "BOS", "BOS"],
            "season": [2025] * 5,
            "pa": [500, 400, 300, 550, 450],
            "ab": [450, 360, 270, 495, 405],
            "hits": [135, 100, 78, 148, 121],
            "hr": [30, 20, 10, 35, 25],
            "bb": [60, 48, 36, 66, 54],
            "so": [100, 90, 70, 110, 95],
            "avg": [0.300, 0.278, 0.289, 0.299, 0.299],
            "obp": [0.380, 0.355, 0.360, 0.390, 0.370],
            "slg": [0.520, 0.470, 0.450, 0.540, 0.510],
            "ops": [0.900, 0.825, 0.810, 0.930, 0.880],
        }
    )


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "NYY",
        "away_team": "BOS",
        "season": 2025,
    }


@pytest.fixture()
def sample_statcast_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "player_id": [1, 2, 3, 4, 5],
            "season": [2025] * 5,
            "xwoba": [0.380, 0.350, 0.340, 0.400, 0.370],
            "barrel_pct": [12.0, 10.0, 8.0, 14.0, 11.0],
            "hard_hit_pct": [42.0, 38.0, 35.0, 45.0, 40.0],
            "exit_velocity_avg": [91.0, 89.0, 87.0, 93.0, 90.0],
        }
    )


class TestBattingFeatureExtractor:
    def test_feature_names_complete(self, sample_batting_df, sample_game):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df)
        expected = {
            "home_team_ops",
            "away_team_ops",
            "home_team_slg",
            "away_team_slg",
            "home_team_obp",
            "away_team_obp",
            "home_team_avg",
            "away_team_avg",
            "home_team_hr_rate",
            "away_team_hr_rate",
            "home_team_bb_rate",
            "away_team_bb_rate",
            "home_team_so_rate",
            "away_team_so_rate",
            "home_team_iso",
            "away_team_iso",
            "ops_diff",
            "iso_diff",
            "home_team_xwoba",
            "away_team_xwoba",
            "home_barrel_pct",
            "away_barrel_pct",
            "home_hard_hit_pct",
            "away_hard_hit_pct",
            "home_avg_exit_velo",
            "away_avg_exit_velo",
            "home_xwoba_diff",
            "away_xwoba_diff",
        }
        assert set(features.keys()) == expected

    def test_pa_weighted_ops(self, sample_batting_df, sample_game):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df)
        # NYY PA-weighted OPS: (0.900*500 + 0.825*400 + 0.810*300) / 1200
        expected_nyx = (0.900 * 500 + 0.825 * 400 + 0.810 * 300) / 1200
        assert features["home_team_ops"] == pytest.approx(expected_nyx, rel=1e-4)

    def test_iso_calculation(self, sample_batting_df, sample_game):
        """ISO = SLG - AVG (both PA-weighted)."""
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df)
        h_iso = features["home_team_iso"]
        h_slg = features["home_team_slg"]
        h_avg = features["home_team_avg"]
        assert h_iso is not None
        assert not math.isnan(h_iso)
        assert h_iso == pytest.approx(h_slg - h_avg, rel=1e-4)

    def test_hr_rate(self, sample_batting_df, sample_game):
        """HR rate = total HRs / total ABs."""
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df)
        # NYY: (30+20+10) / (450+360+270) = 60/1080
        expected = 60 / 1080
        assert features["home_team_hr_rate"] == pytest.approx(expected, rel=1e-4)

    def test_bb_rate(self, sample_batting_df, sample_game):
        """BB rate = total BBs / total PAs."""
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df)
        expected = (60 + 48 + 36) / (500 + 400 + 300)
        assert features["home_team_bb_rate"] == pytest.approx(expected, rel=1e-4)

    def test_so_rate(self, sample_batting_df, sample_game):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df)
        expected = (100 + 90 + 70) / (500 + 400 + 300)
        assert features["home_team_so_rate"] == pytest.approx(expected, rel=1e-4)

    def test_ops_diff(self, sample_batting_df, sample_game):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df)
        assert features["ops_diff"] == pytest.approx(
            features["home_team_ops"] - features["away_team_ops"], rel=1e-4
        )

    def test_iso_diff(self, sample_batting_df, sample_game):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df)
        assert features["iso_diff"] == pytest.approx(
            features["home_team_iso"] - features["away_team_iso"], rel=1e-4
        )

    def test_xwoba_with_statcast(self, sample_batting_df, sample_game, sample_statcast_df):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df, sample_statcast_df)
        # NYY players 1,2,3 → mean xwoba = (0.380+0.350+0.340)/3
        expected_nyx = (0.380 + 0.350 + 0.340) / 3
        assert features["home_team_xwoba"] == pytest.approx(expected_nyx, rel=1e-4)

    def test_xwoba_without_statcast(self, sample_batting_df, sample_game):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df, statcast_df=None)
        assert math.isnan(features["home_team_xwoba"])
        assert math.isnan(features["away_team_xwoba"])

    def test_empty_batting_df_returns_nan(self, sample_game):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_none_batting_df_returns_nan(self, sample_game):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_min_pa_filter(self, sample_game):
        """Batters with < 50 PA are excluded."""
        df = pd.DataFrame(
            {
                "player_id": [1, 2],
                "team": ["NYY", "NYY"],
                "season": [2025, 2025],
                "pa": [200, 30],  # player 2 below min_pa
                "ab": [180, 25],
                "hits": [54, 10],
                "hr": [10, 2],
                "bb": [20, 5],
                "so": [40, 10],
                "avg": [0.300, 0.400],
                "obp": [0.380, 0.450],
                "slg": [0.500, 0.600],
                "ops": [0.880, 1.050],
            }
        )
        game = {"home_team": "NYY", "away_team": "BOS", "season": 2025}
        ext = BattingFeatureExtractor()
        features = ext.extract(game, df)
        # Only player 1 counted
        assert features["home_team_ops"] == pytest.approx(0.880)

    def test_season_filtering(self):
        """Only batting stats from the matching season are used."""
        df = pd.DataFrame(
            {
                "player_id": [1, 1],
                "team": ["NYY", "NYY"],
                "season": [2025, 2024],
                "pa": [500, 500],
                "ab": [450, 450],
                "hits": [135, 100],
                "hr": [30, 10],
                "bb": [60, 40],
                "so": [100, 80],
                "avg": [0.300, 0.222],
                "obp": [0.380, 0.300],
                "slg": [0.520, 0.380],
                "ops": [0.900, 0.680],
            }
        )
        game = {"home_team": "NYY", "away_team": "BOS", "season": 2025}
        ext = BattingFeatureExtractor()
        features = ext.extract(game, df)
        assert features["home_team_ops"] == pytest.approx(0.900)

    def test_barrel_pct_with_statcast(self, sample_batting_df, sample_game, sample_statcast_df):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df, sample_statcast_df)
        # NYY players 1,2,3 → mean barrel_pct = (12+10+8)/3 = 10.0
        assert features["home_barrel_pct"] == pytest.approx(10.0, rel=1e-4)
        # BOS players 4,5 → mean barrel_pct = (14+11)/2 = 12.5
        assert features["away_barrel_pct"] == pytest.approx(12.5, rel=1e-4)

    def test_hard_hit_pct_with_statcast(self, sample_batting_df, sample_game, sample_statcast_df):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df, sample_statcast_df)
        # NYY: (42+38+35)/3 = 38.333
        assert features["home_hard_hit_pct"] == pytest.approx(38.333, rel=1e-3)
        # BOS: (45+40)/2 = 42.5
        assert features["away_hard_hit_pct"] == pytest.approx(42.5, rel=1e-4)

    def test_avg_exit_velo_with_statcast(self, sample_batting_df, sample_game, sample_statcast_df):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df, sample_statcast_df)
        # NYY: (91+89+87)/3 = 89.0
        assert features["home_avg_exit_velo"] == pytest.approx(89.0, rel=1e-4)
        # BOS: (93+90)/2 = 91.5
        assert features["away_avg_exit_velo"] == pytest.approx(91.5, rel=1e-4)

    def test_xwoba_diff_with_statcast(self, sample_batting_df, sample_game, sample_statcast_df):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df, sample_statcast_df)
        # xwoba_diff = xwoba - obp (proxy for over/underperformance)
        h_xwoba = features["home_team_xwoba"]
        h_obp = features["home_team_obp"]
        assert features["home_xwoba_diff"] == pytest.approx(h_xwoba - h_obp, rel=1e-4)

    def test_statcast_features_nan_without_statcast(self, sample_batting_df, sample_game):
        ext = BattingFeatureExtractor()
        features = ext.extract(sample_game, sample_batting_df, statcast_df=None)
        assert math.isnan(features["home_barrel_pct"])
        assert math.isnan(features["away_barrel_pct"])
        assert math.isnan(features["home_hard_hit_pct"])
        assert math.isnan(features["home_avg_exit_velo"])
        assert math.isnan(features["home_xwoba_diff"])
