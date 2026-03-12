"""Tests for NHL SituationalFeatureExtractor."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.nhl.features.situational import SituationalFeatureExtractor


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
    """10 games per team, BOS always wins at home, TOR always wins away."""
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
                "away_score": 3,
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
                "home_score": 2,
                "away_score": 3,
                "game_state": "FINAL",
            }
        )
    return pd.DataFrame(rows)


class TestSituationalFeatureExtractor:
    def test_feature_names_complete(self, sample_game, games_df):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        expected = {
            "home_ice_advantage",
            "rest_days_home",
            "rest_days_away",
            "rest_days_diff",
            "home_back_to_back",
            "away_back_to_back",
            "home_win_pct_season",
            "away_win_pct_season",
            "home_home_win_pct",
            "away_away_win_pct",
            "games_into_season",
            "is_playoff_hunt",
        }
        assert set(features.keys()) == expected

    def test_feature_count(self):
        ext = SituationalFeatureExtractor()
        assert len(ext._feature_names()) == 12

    def test_home_ice_advantage_always_one(self, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, None)
        assert features["home_ice_advantage"] == 1.0

    def test_rest_days(self, sample_game, games_df):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # Both teams' last game was March 5, game_date is March 15 -> 10 days
        # But rest is capped at 7
        assert features["rest_days_home"] == pytest.approx(7.0)
        assert features["rest_days_away"] == pytest.approx(7.0)

    def test_rest_days_diff(self, sample_game, games_df):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        assert features["rest_days_diff"] == pytest.approx(0.0)

    def test_back_to_back_detection(self):
        """Team that played yesterday has back-to-back = 1."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 3, 10),
        }
        df = pd.DataFrame(
            {
                "season": [2025, 2025],
                "game_date": [date(2025, 3, 9), date(2025, 3, 7)],
                "home_team": ["BOS", "TOR"],
                "away_team": ["MTL", "OTT"],
                "home_score": [3, 4],
                "away_score": [2, 3],
                "game_state": ["FINAL", "FINAL"],
            }
        )
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, df)
        assert features["home_back_to_back"] == 1.0
        assert features["rest_days_home"] == pytest.approx(1.0)
        assert features["away_back_to_back"] == 0.0
        assert features["rest_days_away"] == pytest.approx(3.0)

    def test_rest_cap_at_seven(self):
        """Rest days capped at 7 even with longer gaps."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 3, 20),
        }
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
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, df)
        assert features["rest_days_home"] == pytest.approx(7.0)
        assert features["rest_days_away"] == pytest.approx(7.0)

    def test_no_previous_games_rest_capped(self):
        """Team with no prior games gets rest = _REST_CAP."""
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
                "game_state": ["FINAL"],
            }
        )
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, df)
        assert features["rest_days_home"] == pytest.approx(7.0)
        assert features["rest_days_away"] == pytest.approx(7.0)

    def test_home_win_pct_season(self, sample_game, games_df):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # BOS: 5 home wins + 0 away wins = 5/10 = 0.5
        assert features["home_win_pct_season"] == pytest.approx(0.5)

    def test_away_win_pct_season(self, sample_game, games_df):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # TOR: 5 home wins + 5 away wins = 10/10 = 1.0
        assert features["away_win_pct_season"] == pytest.approx(1.0)

    def test_home_home_win_pct(self, sample_game, games_df):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # BOS at home: 5 wins / 5 games = 1.0
        assert features["home_home_win_pct"] == pytest.approx(1.0)

    def test_away_away_win_pct(self, sample_game, games_df):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # TOR on road: 5 wins / 5 games = 1.0
        assert features["away_away_win_pct"] == pytest.approx(1.0)

    def test_games_into_season(self, sample_game, games_df):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # BOS has 10 games in 82-game season = 10/82
        expected = 10.0 / 82.0
        assert features["games_into_season"] == pytest.approx(expected, rel=1e-4)

    def test_games_into_season_capped_at_one(self):
        """games_into_season cannot exceed 1.0."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2026, 5, 1),
        }
        rows = [
            {
                "season": 2025,
                "game_date": date(2025, 10, 1 + i % 28),
                "home_team": "BOS" if i % 2 == 0 else "MTL",
                "away_team": "MTL" if i % 2 == 0 else "BOS",
                "home_score": 3,
                "away_score": 2,
                "game_state": "FINAL",
            }
            for i in range(90)
        ]
        df = pd.DataFrame(rows)
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, df)
        assert features["games_into_season"] <= 1.0

    def test_is_playoff_hunt_outside_march_april(self, sample_game, games_df):
        """Playoff hunt is 0.0 in non-March/April months."""
        game = dict(sample_game)
        game["game_date"] = date(2025, 1, 15)
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, games_df)
        assert features["is_playoff_hunt"] == 0.0

    def test_is_playoff_hunt_no_standings(self, sample_game, games_df):
        """Without standings_df, playoff_hunt defaults to 0.0 even in March."""
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df, standings_df=None)
        assert features["is_playoff_hunt"] == 0.0

    def test_none_games_df_partial_nan(self, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, None)
        assert features["home_ice_advantage"] == 1.0
        assert math.isnan(features["rest_days_home"])
        assert math.isnan(features["home_win_pct_season"])

    def test_no_game_date_returns_early(self):
        """Without game_date, most features stay NaN but home_ice is set."""
        game = {"home_team": "BOS", "away_team": "TOR", "season": 2025}
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, pd.DataFrame())
        assert features["home_ice_advantage"] == 1.0
        assert math.isnan(features["rest_days_home"])

    def test_string_game_date_parsed(self, games_df):
        """game_date as string is parsed correctly."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": "2025-03-15",
        }
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, games_df)
        # Should still work; rest days computed
        assert not math.isnan(features["rest_days_home"])

    def test_playoff_hunt_in_march_with_standings(self, sample_game, games_df):
        """Playoff hunt check runs in March when standings are provided."""
        # Build minimal standings with enough teams
        teams_east = [
            "BOS",
            "BUF",
            "DET",
            "FLA",
            "MTL",
            "OTT",
            "TBL",
            "TOR",
            "CAR",
            "CBJ",
            "NJD",
            "NYI",
            "NYR",
            "PHI",
            "PIT",
            "WSH",
        ]
        standings = pd.DataFrame(
            {
                "season": [2025] * len(teams_east),
                "team": teams_east,
                "as_of_date": [date(2025, 3, 14)] * len(teams_east),
                "points": [90, 85, 80, 75, 70, 65, 60, 55, 95, 88, 82, 78, 73, 68, 63, 58],
                "conference": ["E"] * len(teams_east),
                "division": ["ATL"] * 8 + ["MET"] * 8,
            }
        )
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df, standings_df=standings)
        # BOS has 90 points, 8th place is 55 => well within hunt
        assert features["is_playoff_hunt"] == 1.0

    def test_win_pct_no_games_for_team(self):
        """Team not in games_df results in NaN win%."""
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
                "game_state": ["FINAL"],
            }
        )
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, df)
        assert math.isnan(features["home_win_pct_season"])
        assert math.isnan(features["away_win_pct_season"])
