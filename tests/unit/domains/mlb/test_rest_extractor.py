"""Tests for MLB RestExtractor."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.mlb.features.rest import RestExtractor


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "NYY",
        "away_team": "BOS",
        "season": 2025,
        "game_date": date(2025, 7, 10),
    }


@pytest.fixture()
def games_df() -> pd.DataFrame:
    """Games history with NYY playing daily Jul 6-9, BOS playing Jul 7 and Jul 9."""
    rows = [
        # NYY played Jul 6, 7, 8, 9 (4 games in 4 days)
        {
            "season": 2025,
            "game_date": date(2025, 7, 6),
            "home_team": "NYY",
            "away_team": "TBR",
            "home_score": 5,
            "away_score": 3,
            "status": "Final",
        },
        {
            "season": 2025,
            "game_date": date(2025, 7, 7),
            "home_team": "NYY",
            "away_team": "TBR",
            "home_score": 4,
            "away_score": 2,
            "status": "Final",
        },
        {
            "season": 2025,
            "game_date": date(2025, 7, 8),
            "home_team": "TBR",
            "away_team": "NYY",
            "home_score": 1,
            "away_score": 3,
            "status": "Final",
        },
        {
            "season": 2025,
            "game_date": date(2025, 7, 9),
            "home_team": "NYY",
            "away_team": "TBR",
            "home_score": 6,
            "away_score": 1,
            "status": "Final",
        },
        # BOS played Jul 7 and Jul 9
        {
            "season": 2025,
            "game_date": date(2025, 7, 7),
            "home_team": "BOS",
            "away_team": "BAL",
            "home_score": 3,
            "away_score": 2,
            "status": "Final",
        },
        {
            "season": 2025,
            "game_date": date(2025, 7, 9),
            "home_team": "BAL",
            "away_team": "BOS",
            "home_score": 1,
            "away_score": 4,
            "status": "Final",
        },
    ]
    return pd.DataFrame(rows)


class TestRestExtractor:
    def test_feature_names_complete(self, sample_game, games_df):
        ext = RestExtractor()
        features = ext.extract(sample_game, games_df)
        expected = {
            "home_days_rest",
            "away_days_rest",
            "home_back_to_back",
            "away_back_to_back",
            "home_games_last_7d",
            "away_games_last_7d",
            "rest_advantage",
            "fatigue_flag",
        }
        assert set(features.keys()) == expected

    def test_days_rest(self, sample_game, games_df):
        ext = RestExtractor()
        features = ext.extract(sample_game, games_df)
        # NYY last played Jul 9, game is Jul 10 → 1 day rest
        assert features["home_days_rest"] == pytest.approx(1.0)
        # BOS last played Jul 9, game is Jul 10 → 1 day rest
        assert features["away_days_rest"] == pytest.approx(1.0)

    def test_back_to_back(self, sample_game, games_df):
        ext = RestExtractor()
        features = ext.extract(sample_game, games_df)
        # Both teams have 1 day rest → back-to-back
        assert features["home_back_to_back"] == 1.0
        assert features["away_back_to_back"] == 1.0

    def test_no_back_to_back_with_rest(self):
        """Team with 2+ days rest is not back-to-back."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 15),
        }
        games_df = pd.DataFrame(
            [
                {
                    "season": 2025,
                    "game_date": date(2025, 7, 12),
                    "home_team": "NYY",
                    "away_team": "BOS",
                    "home_score": 3,
                    "away_score": 2,
                    "status": "Final",
                }
            ]
        )
        ext = RestExtractor()
        features = ext.extract(game, games_df)
        assert features["home_back_to_back"] == 0.0
        assert features["away_back_to_back"] == 0.0
        assert features["home_days_rest"] == pytest.approx(3.0)

    def test_games_last_7d(self, sample_game, games_df):
        ext = RestExtractor()
        features = ext.extract(sample_game, games_df)
        # NYY games Jul 4-9 (7 days before Jul 10): Jul 6,7,8,9 = 4 games
        assert features["home_games_last_7d"] == pytest.approx(4.0)
        # BOS games Jul 4-9: Jul 7, 9 = 2 games
        assert features["away_games_last_7d"] == pytest.approx(2.0)

    def test_rest_advantage(self, sample_game, games_df):
        ext = RestExtractor()
        features = ext.extract(sample_game, games_df)
        expected = features["home_days_rest"] - features["away_days_rest"]
        assert features["rest_advantage"] == pytest.approx(expected)

    def test_fatigue_flag_triggered(self, sample_game, games_df):
        ext = RestExtractor()
        features = ext.extract(sample_game, games_df)
        # NYY played Jul 8,9 (2 games in 3 days before Jul 10) → fatigue
        assert features["fatigue_flag"] == 1.0

    def test_fatigue_flag_not_triggered(self):
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 15),
        }
        games_df = pd.DataFrame(
            [
                {
                    "season": 2025,
                    "game_date": date(2025, 7, 10),
                    "home_team": "NYY",
                    "away_team": "BOS",
                    "home_score": 3,
                    "away_score": 2,
                    "status": "Final",
                }
            ]
        )
        ext = RestExtractor()
        features = ext.extract(game, games_df)
        # Only 1 game in last 3 days → no fatigue
        assert features["fatigue_flag"] == 0.0

    def test_rest_cap(self):
        """Days rest capped at 7 for extreme gaps like All-Star break."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 20),
        }
        games_df = pd.DataFrame(
            [
                {
                    "season": 2025,
                    "game_date": date(2025, 7, 1),
                    "home_team": "NYY",
                    "away_team": "BOS",
                    "home_score": 5,
                    "away_score": 3,
                    "status": "Final",
                }
            ]
        )
        ext = RestExtractor()
        features = ext.extract(game, games_df)
        assert features["home_days_rest"] == 7.0  # capped, not 19

    def test_no_game_date_returns_nan(self):
        game = {"home_team": "NYY", "away_team": "BOS", "season": 2025}
        ext = RestExtractor()
        features = ext.extract(game, pd.DataFrame())
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_none_games_df_returns_nan(self, sample_game):
        ext = RestExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_no_prior_games_gives_max_rest(self, sample_game):
        """First game of season for a team → rest capped at 7.

        Uses a games_df with other teams' games so the DataFrame isn't
        empty (empty triggers early-return NaN).
        """
        other_team_games = pd.DataFrame(
            [
                {
                    "season": 2025,
                    "game_date": date(2025, 7, 9),
                    "home_team": "LAD",
                    "away_team": "SFG",
                    "home_score": 4,
                    "away_score": 2,
                    "status": "Final",
                }
            ]
        )
        ext = RestExtractor()
        features = ext.extract(sample_game, other_team_games)
        assert features["home_days_rest"] == 7.0
        assert features["away_days_rest"] == 7.0

    def test_season_filtering(self):
        """Only games from matching season are used."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 10),
        }
        games_df = pd.DataFrame(
            [
                # 2024 game (should be ignored)
                {
                    "season": 2024,
                    "game_date": date(2024, 7, 9),
                    "home_team": "NYY",
                    "away_team": "BOS",
                    "home_score": 5,
                    "away_score": 3,
                    "status": "Final",
                },
            ]
        )
        ext = RestExtractor()
        features = ext.extract(game, games_df)
        # No 2025 games → max rest
        assert features["home_days_rest"] == 7.0
