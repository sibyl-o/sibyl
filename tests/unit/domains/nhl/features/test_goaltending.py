"""Tests for NHL GoaltendingFeatureExtractor."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from sibyl.domains.nhl.features.goaltending import (
    _LEAGUE_AVG_SV_PCT,
    GoaltendingFeatureExtractor,
)


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "BOS",
        "away_team": "TOR",
        "season": 2025,
        "home_starter_id": 100,
        "away_starter_id": 200,
    }


@pytest.fixture()
def goalie_df() -> pd.DataFrame:
    return pd.DataFrame({
        "player_id": [100, 101, 200, 201],
        "team": ["BOS", "BOS", "TOR", "TOR"],
        "season": [2025, 2025, 2025, 2025],
        "games_played": [45, 20, 50, 15],
        "games_started": [42, 18, 48, 12],
        "wins": [25, 10, 28, 6],
        "losses": [12, 6, 15, 5],
        "ot_losses": [5, 2, 5, 1],
        "save_pct": [0.920, 0.905, 0.915, 0.900],
        "gaa": [2.40, 2.90, 2.60, 3.10],
        "shutouts": [4, 1, 3, 0],
        "saves": [1200, 500, 1300, 400],
        "shots_against": [1304, 553, 1421, 444],
        "goals_against": [104, 53, 121, 44],
        "toi": [2700.0, 1080.0, 3000.0, 900.0],
    })


class TestGoaltendingFeatureExtractor:
    def test_feature_names_complete(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        expected = {
            "home_starter_sv_pct", "home_starter_gaa", "home_starter_gsaa",
            "home_starter_shutouts", "home_starter_games_started",
            "away_starter_sv_pct", "away_starter_gaa", "away_starter_gsaa",
            "away_starter_shutouts", "away_starter_games_started",
            "starter_sv_pct_diff", "starter_gaa_diff", "starter_gsaa_diff",
            "home_backup_gaa", "away_backup_gaa",
        }
        assert set(features.keys()) == expected

    def test_feature_count(self):
        ext = GoaltendingFeatureExtractor()
        assert len(ext._feature_names()) == 15

    def test_home_starter_sv_pct(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["home_starter_sv_pct"] == pytest.approx(0.920)

    def test_away_starter_sv_pct(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["away_starter_sv_pct"] == pytest.approx(0.915)

    def test_home_starter_gaa(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["home_starter_gaa"] == pytest.approx(2.40)

    def test_away_starter_gaa(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["away_starter_gaa"] == pytest.approx(2.60)

    def test_home_starter_shutouts(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["home_starter_shutouts"] == pytest.approx(4.0)

    def test_home_starter_games_started(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["home_starter_games_started"] == pytest.approx(42.0)

    def test_gsaa_calculation(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        # GSAA = saves - (shots_against * league_avg)
        expected_home = 1200 - (1304 * _LEAGUE_AVG_SV_PCT)
        expected_away = 1300 - (1421 * _LEAGUE_AVG_SV_PCT)
        assert features["home_starter_gsaa"] == pytest.approx(expected_home, rel=1e-4)
        assert features["away_starter_gsaa"] == pytest.approx(expected_away, rel=1e-4)

    def test_sv_pct_diff(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        expected = 0.920 - 0.915
        assert features["starter_sv_pct_diff"] == pytest.approx(expected, rel=1e-4)

    def test_gaa_diff(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        # gaa_diff = away_gaa - home_gaa (positive = home better)
        expected = 2.60 - 2.40
        assert features["starter_gaa_diff"] == pytest.approx(expected, rel=1e-4)

    def test_gsaa_diff(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        home_gsaa = 1200 - (1304 * _LEAGUE_AVG_SV_PCT)
        away_gsaa = 1300 - (1421 * _LEAGUE_AVG_SV_PCT)
        expected = home_gsaa - away_gsaa
        assert features["starter_gsaa_diff"] == pytest.approx(expected, rel=1e-4)

    def test_backup_gaa(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        # BOS backup is player 101 (gaa=2.90), TOR backup is player 201 (gaa=3.10)
        assert features["home_backup_gaa"] == pytest.approx(2.90)
        assert features["away_backup_gaa"] == pytest.approx(3.10)

    def test_fallback_to_most_started_goalie(self, goalie_df):
        """When no starter ID given, uses goalie with most games started."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, goalie_df)
        # Player 100 has 42 GS (most for BOS), should be selected
        assert features["home_starter_sv_pct"] == pytest.approx(0.920)
        assert features["home_starter_gaa"] == pytest.approx(2.40)

    def test_backup_when_no_starter_id(self, goalie_df):
        """Without starter ID, backup is the second-most-started goalie."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, goalie_df)
        # Fallback starter = 100, so backup = 101 (gaa=2.90)
        assert features["home_backup_gaa"] == pytest.approx(2.90)

    def test_none_goalie_df_returns_nan(self, sample_game):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_empty_goalie_df_returns_nan(self, sample_game):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_missing_starter_in_df(self, goalie_df):
        """Starter not found in goalie_df falls back to team's most-started."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "home_starter_id": 99999,  # not in df
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, goalie_df)
        # Falls back to most-started BOS goalie (100)
        assert features["home_starter_sv_pct"] == pytest.approx(0.920)
        assert features["away_starter_sv_pct"] == pytest.approx(0.915)

    def test_season_filtering(self, sample_game):
        """Only goalies from the matching season are used."""
        df = pd.DataFrame({
            "player_id": [100, 100],
            "team": ["BOS", "BOS"],
            "season": [2025, 2024],
            "games_played": [45, 50],
            "games_started": [42, 48],
            "wins": [25, 30],
            "losses": [12, 10],
            "ot_losses": [5, 4],
            "save_pct": [0.920, 0.900],
            "gaa": [2.40, 3.00],
            "shutouts": [4, 2],
            "saves": [1200, 1100],
            "shots_against": [1304, 1222],
            "goals_against": [104, 122],
            "toi": [2700.0, 2800.0],
        })
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert features["home_starter_sv_pct"] == pytest.approx(0.920)
        assert features["home_starter_gaa"] == pytest.approx(2.40)

    def test_single_team_goalie_no_backup(self):
        """Team with only one goalie -> backup GAA is NaN."""
        df = pd.DataFrame({
            "player_id": [100, 200],
            "team": ["BOS", "TOR"],
            "season": [2025, 2025],
            "games_played": [50, 50],
            "games_started": [50, 50],
            "wins": [30, 28],
            "losses": [15, 17],
            "ot_losses": [5, 5],
            "save_pct": [0.920, 0.915],
            "gaa": [2.40, 2.60],
            "shutouts": [5, 3],
            "saves": [1300, 1400],
            "shots_against": [1413, 1530],
            "goals_against": [113, 130],
            "toi": [3000.0, 3000.0],
        })
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, df)
        assert math.isnan(features["home_backup_gaa"])
        assert math.isnan(features["away_backup_gaa"])

    def test_missing_save_pct_column(self, sample_game):
        """Goalie row without save_pct returns NaN for that stat."""
        df = pd.DataFrame({
            "player_id": [100, 200],
            "team": ["BOS", "TOR"],
            "season": [2025, 2025],
            "games_played": [50, 50],
            "games_started": [50, 50],
            "gaa": [2.40, 2.60],
            "shutouts": [5, 3],
            "saves": [1300, 1400],
            "shots_against": [1413, 1530],
            "goals_against": [113, 130],
        })
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert math.isnan(features["home_starter_sv_pct"])
        assert math.isnan(features["away_starter_sv_pct"])
        # GAA should still work
        assert features["home_starter_gaa"] == pytest.approx(2.40)

    def test_missing_saves_column_gsaa_nan(self, sample_game):
        """Without saves column, GSAA is NaN."""
        df = pd.DataFrame({
            "player_id": [100, 200],
            "team": ["BOS", "TOR"],
            "season": [2025, 2025],
            "games_played": [50, 50],
            "games_started": [50, 50],
            "save_pct": [0.920, 0.915],
            "gaa": [2.40, 2.60],
            "shutouts": [5, 3],
            "shots_against": [1413, 1530],
        })
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert math.isnan(features["home_starter_gsaa"])
        assert math.isnan(features["away_starter_gsaa"])
