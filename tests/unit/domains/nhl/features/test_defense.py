"""Tests for NHL DefenseFeatureExtractor."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.nhl.features.defense import DefenseFeatureExtractor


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
    """BOS home: allows 2 goals/28 shots; BOS away: allows 3 goals/30 shots.
    TOR home: allows 1 goal/22 shots; TOR away: allows 3 goals/30 shots."""
    rows = []
    for i in range(5):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "BOS",
                "away_team": "MTL",
                "home_score": 3,
                "away_score": 2,
                "home_shots": 30,
                "away_shots": 28,
                "game_state": "FINAL",
            }
        )
    for i in range(5):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "MTL",
                "away_team": "BOS",
                "home_score": 3,
                "away_score": 2,
                "home_shots": 30,
                "away_shots": 32,
                "game_state": "FINAL",
            }
        )
    for i in range(5):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "TOR",
                "away_team": "OTT",
                "home_score": 4,
                "away_score": 1,
                "home_shots": 35,
                "away_shots": 22,
                "game_state": "FINAL",
            }
        )
    for i in range(5):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "OTT",
                "away_team": "TOR",
                "home_score": 3,
                "away_score": 3,
                "home_shots": 30,
                "away_shots": 30,
                "game_state": "FINAL",
            }
        )
    return pd.DataFrame(rows)


@pytest.fixture()
def skater_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "player_id": [10, 20, 30, 40],
            "team": ["BOS", "BOS", "TOR", "TOR"],
            "season": [2025, 2025, 2025, 2025],
            "plus_minus": [15, 10, 20, -5],
            "pp_goals": [8, 5, 10, 4],
            "games_played": [60, 58, 62, 55],
        }
    )


class TestDefenseFeatureExtractor:
    def test_feature_names_complete(self, sample_game, games_df, skater_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        expected = {
            "home_ga_per_game",
            "away_ga_per_game",
            "home_sa_per_game",
            "away_sa_per_game",
            "home_pk_pct",
            "away_pk_pct",
            "home_team_plus_minus",
            "away_team_plus_minus",
            "ga_per_game_diff",
            "sa_per_game_diff",
        }
        assert set(features.keys()) == expected

    def test_feature_count(self):
        ext = DefenseFeatureExtractor()
        assert len(ext._feature_names()) == 10

    def test_home_ga_per_game(self, sample_game, games_df, skater_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # BOS at home: allows 2 (opponent scores 2 per game) x5
        # BOS away: allows 3 (home_score of MTL) x5
        # Total GA = 10 + 15 = 25, games = 10
        assert features["home_ga_per_game"] == pytest.approx(2.5)

    def test_away_ga_per_game(self, sample_game, games_df, skater_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # TOR at home: allows 1 x5 = 5
        # TOR away: allows 3 (OTT home_score) x5 = 15
        # Total = 20, games = 10 -> 2.0
        assert features["away_ga_per_game"] == pytest.approx(2.0)

    def test_home_sa_per_game(self, sample_game, games_df, skater_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # BOS at home: allows 28 shots x5 = 140
        # BOS away: allows 30 shots x5 = 150
        # Total = 290 / 10 = 29.0
        assert features["home_sa_per_game"] == pytest.approx(29.0)

    def test_away_sa_per_game(self, sample_game, games_df, skater_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # TOR at home: allows 22 shots x5 = 110
        # TOR away: allows 30 shots x5 = 150
        # Total = 260 / 10 = 26.0
        assert features["away_sa_per_game"] == pytest.approx(26.0)

    def test_ga_per_game_diff(self, sample_game, games_df, skater_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # diff = away_ga - home_ga (positive = home better)
        # 2.0 - 2.5 = -0.5
        assert features["ga_per_game_diff"] == pytest.approx(-0.5)

    def test_sa_per_game_diff(self, sample_game, games_df, skater_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # diff = away_sa - home_sa (positive = home better)
        # 26.0 - 29.0 = -3.0
        assert features["sa_per_game_diff"] == pytest.approx(-3.0)

    def test_team_plus_minus(self, sample_game, games_df, skater_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # BOS: 15 + 10 = 25
        assert features["home_team_plus_minus"] == pytest.approx(25.0)
        # TOR: 20 + (-5) = 15
        assert features["away_team_plus_minus"] == pytest.approx(15.0)

    def test_pk_pct_computed(self, sample_game, games_df, skater_df):
        """PK% should be a float in [0, 1]."""
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        assert not math.isnan(features["home_pk_pct"])
        assert 0.0 <= features["home_pk_pct"] <= 1.0
        assert not math.isnan(features["away_pk_pct"])
        assert 0.0 <= features["away_pk_pct"] <= 1.0

    def test_none_games_df_returns_nan(self, sample_game, skater_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, None, skater_df)
        assert math.isnan(features["home_ga_per_game"])
        assert math.isnan(features["away_ga_per_game"])

    def test_none_skater_df_returns_nan_for_pm(self, sample_game, games_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, None)
        assert math.isnan(features["home_team_plus_minus"])
        assert math.isnan(features["away_team_plus_minus"])
        # GA should still be computed from games_df
        assert not math.isnan(features["home_ga_per_game"])

    def test_empty_games_df(self, sample_game, skater_df):
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame(), skater_df)
        assert math.isnan(features["home_ga_per_game"])

    def test_team_not_in_games_df(self, skater_df):
        game = {
            "home_team": "NYR",
            "away_team": "NYI",
            "season": 2025,
            "game_date": date(2025, 3, 15),
        }
        df = pd.DataFrame(
            {
                "season": [2025],
                "game_date": [date(2025, 3, 1)],
                "home_team": ["BOS"],
                "away_team": ["TOR"],
                "home_score": [3],
                "away_score": [2],
                "home_shots": [30],
                "away_shots": [25],
                "game_state": ["FINAL"],
            }
        )
        ext = DefenseFeatureExtractor()
        features = ext.extract(game, df, skater_df)
        assert math.isnan(features["home_ga_per_game"])
        assert math.isnan(features["away_ga_per_game"])

    def test_season_filtering(self, sample_game, skater_df):
        """Only games from the matching season are used."""
        df = pd.DataFrame(
            {
                "season": [2025, 2024],
                "game_date": [date(2025, 3, 1), date(2024, 3, 1)],
                "home_team": ["BOS", "BOS"],
                "away_team": ["TOR", "TOR"],
                "home_score": [3, 10],
                "away_score": [2, 0],
                "home_shots": [30, 50],
                "away_shots": [25, 15],
                "game_state": ["FINAL", "FINAL"],
            }
        )
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, df, skater_df)
        # BOS GA from 2025 only: opponent scored 2 in 1 game
        assert features["home_ga_per_game"] == pytest.approx(2.0)

    def test_excludes_future_games(self, sample_game, skater_df):
        """Games on or after game_date are excluded."""
        df = pd.DataFrame(
            {
                "season": [2025, 2025],
                "game_date": [date(2025, 3, 1), date(2025, 3, 20)],
                "home_team": ["BOS", "BOS"],
                "away_team": ["MTL", "MTL"],
                "home_score": [3, 10],
                "away_score": [2, 0],
                "home_shots": [30, 50],
                "away_shots": [25, 15],
                "game_state": ["FINAL", "FINAL"],
            }
        )
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, df, skater_df)
        assert features["home_ga_per_game"] == pytest.approx(2.0)

    def test_missing_plus_minus_column(self, sample_game, games_df):
        """Skater df without plus_minus returns NaN for that feature."""
        sk = pd.DataFrame(
            {
                "player_id": [10, 20],
                "team": ["BOS", "BOS"],
                "season": [2025, 2025],
                "pp_goals": [8, 5],
                "games_played": [60, 58],
            }
        )
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, sk)
        assert math.isnan(features["home_team_plus_minus"])

    def test_pk_pct_nan_when_no_skater_and_no_ga(self, sample_game):
        """PK% requires both GA (from games_df) and skater data."""
        ext = DefenseFeatureExtractor()
        features = ext.extract(sample_game, None, None)
        assert math.isnan(features["home_pk_pct"])
        assert math.isnan(features["away_pk_pct"])
