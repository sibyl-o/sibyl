"""Tests for MLB PitchingFeatureExtractor."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from sibyl.domains.mlb.features.pitching import PitchingFeatureExtractor


@pytest.fixture()
def sample_pitching_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "player_id": [123, 456, 789, 999],
            "team": ["NYY", "NYY", "BOS", "BOS"],
            "era": [3.50, 4.20, 2.80, 3.90],
            "whip": [1.10, 1.30, 0.95, 1.20],
            "k9": [9.5, 7.0, 11.0, 8.0],
            "bb9": [2.5, 3.0, 2.0, 2.8],
            "fip": [3.30, 4.00, 2.60, 3.70],
            "ip": [180.0, 60.0, 200.0, 55.0],
            "gs": [30, 0, 32, 0],  # 123/789 are starters; 456/999 are bullpen
            "season": [2025, 2025, 2025, 2025],
        }
    )


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "NYY",
        "away_team": "BOS",
        "home_starter_id": 123,
        "away_starter_id": 789,
        "season": 2025,
    }


@pytest.fixture()
def sample_statcast_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "player_id": [123, 789],
            "season": [2025, 2025],
            "whiff_pct": [28.5, 31.2],
        }
    )


class TestPitchingFeatureExtractor:
    def test_starter_era(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        assert features["home_starter_era"] == pytest.approx(3.50)
        assert features["away_starter_era"] == pytest.approx(2.80)

    def test_starter_whip(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        assert features["home_starter_whip"] == pytest.approx(1.10)
        assert features["away_starter_whip"] == pytest.approx(0.95)

    def test_starter_k9(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        assert features["home_starter_k9"] == pytest.approx(9.5)
        assert features["away_starter_k9"] == pytest.approx(11.0)

    def test_starter_bb9(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        assert features["home_starter_bb9"] == pytest.approx(2.5)
        assert features["away_starter_bb9"] == pytest.approx(2.0)

    def test_starter_fip(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        assert features["home_starter_fip"] == pytest.approx(3.30)
        assert features["away_starter_fip"] == pytest.approx(2.60)

    def test_starter_ip_per_start(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        # 180 IP / 30 GS = 6.0
        assert features["home_starter_ip_per_start"] == pytest.approx(6.0)
        # 200 IP / 32 GS = 6.25
        assert features["away_starter_ip_per_start"] == pytest.approx(200 / 32)

    def test_era_diff(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        # away_era - home_era = 2.80 - 3.50 = -0.70
        assert features["starter_era_diff"] == pytest.approx(2.80 - 3.50)

    def test_fip_diff(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        assert features["starter_fip_diff"] == pytest.approx(2.60 - 3.30)

    def test_k9_diff(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        # home_k9 - away_k9 = 9.5 - 11.0 = -1.5
        assert features["starter_k9_diff"] == pytest.approx(9.5 - 11.0)

    def test_bullpen_era(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        # NYY bullpen = player 456 only (gs=0): era=4.20, ip=60
        assert features["home_bullpen_era"] == pytest.approx(4.20)
        # BOS bullpen = player 999 only (gs=0): era=3.90, ip=55
        assert features["away_bullpen_era"] == pytest.approx(3.90)

    def test_bullpen_era_diff(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        assert features["bullpen_era_diff"] == pytest.approx(3.90 - 4.20)

    def test_statcast_whiff(self, sample_pitching_df, sample_game, sample_statcast_df):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df, sample_statcast_df)
        assert features["home_starter_whiff_pct"] == pytest.approx(28.5)
        assert features["away_starter_whiff_pct"] == pytest.approx(31.2)

    def test_statcast_whiff_missing(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df, statcast_df=None)
        assert math.isnan(features["home_starter_whiff_pct"])
        assert math.isnan(features["away_starter_whiff_pct"])

    def test_empty_pitching_df_returns_nan(self, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_none_pitching_df_returns_nan(self, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_missing_starter_returns_nan(self, sample_pitching_df):
        """Starter not in pitching_df -> NaN features."""
        ext = PitchingFeatureExtractor()
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "home_starter_id": 99999,  # not in df
            "away_starter_id": 789,
            "season": 2025,
        }
        features = ext.extract(game, sample_pitching_df)
        assert math.isnan(features["home_starter_era"])
        assert features["away_starter_era"] == pytest.approx(2.80)

    def test_feature_names_complete(self, sample_pitching_df, sample_game):
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, sample_pitching_df)
        expected = {
            "home_starter_era",
            "away_starter_era",
            "home_starter_whip",
            "away_starter_whip",
            "home_starter_k9",
            "away_starter_k9",
            "home_starter_bb9",
            "away_starter_bb9",
            "home_starter_fip",
            "away_starter_fip",
            "home_starter_ip_per_start",
            "away_starter_ip_per_start",
            "starter_era_diff",
            "starter_fip_diff",
            "starter_k9_diff",
            "home_bullpen_era",
            "away_bullpen_era",
            "bullpen_era_diff",
            "home_starter_whiff_pct",
            "away_starter_whiff_pct",
        }
        assert set(features.keys()) == expected

    def test_season_filtering(self, sample_game):
        """Only pitchers from the matching season are used."""
        df = pd.DataFrame(
            {
                "player_id": [123, 123],
                "team": ["NYY", "NYY"],
                "era": [3.50, 2.00],
                "whip": [1.10, 1.00],
                "k9": [9.5, 10.0],
                "bb9": [2.5, 2.0],
                "fip": [3.30, 2.90],
                "ip": [180.0, 150.0],
                "gs": [30, 28],
                "season": [2025, 2024],
            }
        )
        ext = PitchingFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert features["home_starter_era"] == pytest.approx(3.50)
