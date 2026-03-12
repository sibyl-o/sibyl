"""Tests for NHL FatigueFeatureExtractor."""

from __future__ import annotations

import math
from datetime import date, timedelta

import pandas as pd
import pytest

from sibyl.domains.nhl.features.fatigue import FatigueFeatureExtractor


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "BOS",
        "away_team": "TOR",
        "season": 2025,
        "game_date": date(2025, 3, 15),
    }


def _make_games_df(rows: list[dict]) -> pd.DataFrame:
    """Helper to build a games DataFrame with the standard columns."""
    return pd.DataFrame(
        rows,
        columns=[
            "season",
            "game_date",
            "home_team",
            "away_team",
            "home_score",
            "away_score",
            "game_state",
        ],
    )


class TestFatigueFeatureExtractor:
    def test_feature_names_count(self):
        ext = FatigueFeatureExtractor()
        assert len(ext._feature_names()) == 8

    def test_feature_names_all_present(self, sample_game):
        ext = FatigueFeatureExtractor()
        # Even with None games_df all keys should be present
        features = ext.extract(sample_game, None)
        expected = {
            "home_games_last_7d",
            "away_games_last_7d",
            "home_games_last_14d",
            "away_games_last_14d",
            "home_fatigue_score",
            "away_fatigue_score",
            "fatigue_advantage",
            "fatigue_flag",
        }
        assert set(features.keys()) == expected

    def test_empty_games_df(self, sample_game):
        ext = FatigueFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for key, val in features.items():
            assert math.isnan(val), f"{key} should be NaN for empty DataFrame"

    def test_none_games_df(self, sample_game):
        ext = FatigueFeatureExtractor()
        features = ext.extract(sample_game, None)
        for key, val in features.items():
            assert math.isnan(val), f"{key} should be NaN for None DataFrame"

    def test_no_prior_games(self):
        """Teams exist in games_df but all games are on or after game_date."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 3, 1),
        }
        df = _make_games_df(
            [
                {
                    "season": 2025,
                    "game_date": date(2025, 3, 1),
                    "home_team": "BOS",
                    "away_team": "TOR",
                    "home_score": 3,
                    "away_score": 2,
                    "game_state": "FINAL",
                }
            ]
        )
        ext = FatigueFeatureExtractor()
        features = ext.extract(game, df)
        assert features["home_games_last_7d"] == 0.0
        assert features["away_games_last_7d"] == 0.0
        assert features["home_fatigue_score"] == 0.0
        assert features["away_fatigue_score"] == 0.0
        assert features["fatigue_advantage"] == 0.0
        assert features["fatigue_flag"] == 0.0

    def test_back_to_back_games(self):
        """Team played yesterday -- games_last_7d should be >= 1."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 3, 10),
        }
        df = _make_games_df(
            [
                {
                    "season": 2025,
                    "game_date": date(2025, 3, 9),
                    "home_team": "BOS",
                    "away_team": "MTL",
                    "home_score": 4,
                    "away_score": 1,
                    "game_state": "FINAL",
                }
            ]
        )
        ext = FatigueFeatureExtractor()
        features = ext.extract(game, df)
        assert features["home_games_last_7d"] >= 1.0
        # Fatigue score for a game 1 day ago = 1/1 = 1.0
        assert features["home_fatigue_score"] == pytest.approx(1.0)

    def test_heavy_schedule(self):
        """Team played 4 games in 5 days -- high fatigue_score, flag=1.0."""
        gd = date(2025, 3, 10)
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": gd,
        }
        rows = []
        # BOS played on Mar 6, 7, 8, 9 (4 games in last 4 days)
        for offset in [4, 3, 2, 1]:
            rows.append(
                {
                    "season": 2025,
                    "game_date": gd - timedelta(days=offset),
                    "home_team": "BOS",
                    "away_team": "MTL",
                    "home_score": 3,
                    "away_score": 2,
                    "game_state": "FINAL",
                }
            )
        df = _make_games_df(rows)
        ext = FatigueFeatureExtractor()
        features = ext.extract(game, df)
        assert features["home_games_last_7d"] == 4.0
        # 1/1 + 1/2 + 1/3 + 1/4 = 2.0833...
        assert features["home_fatigue_score"] == pytest.approx(
            1.0 + 0.5 + 1.0 / 3.0 + 0.25, rel=1e-4
        )
        # 4 games in last 4 days >= 3 threshold
        assert features["fatigue_flag"] == 1.0

    def test_rested_team(self):
        """Team last played 5 days ago -- low fatigue_score, flag=0.0."""
        gd = date(2025, 3, 10)
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": gd,
        }
        df = _make_games_df(
            [
                {
                    "season": 2025,
                    "game_date": gd - timedelta(days=5),
                    "home_team": "BOS",
                    "away_team": "MTL",
                    "home_score": 3,
                    "away_score": 2,
                    "game_state": "FINAL",
                }
            ]
        )
        ext = FatigueFeatureExtractor()
        features = ext.extract(game, df)
        # fatigue_score = 1/5 = 0.2
        assert features["home_fatigue_score"] == pytest.approx(0.2)
        assert features["home_games_last_7d"] == 1.0
        assert features["fatigue_flag"] == 0.0

    def test_fatigue_advantage_positive(self):
        """Home team rested, away team busy -- fatigue_advantage > 0."""
        gd = date(2025, 3, 10)
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": gd,
        }
        rows = [
            # Home team last played 6 days ago (low fatigue)
            {
                "season": 2025,
                "game_date": gd - timedelta(days=6),
                "home_team": "BOS",
                "away_team": "MTL",
                "home_score": 3,
                "away_score": 2,
                "game_state": "FINAL",
            },
            # Away team played yesterday and 2 days ago (high fatigue)
            {
                "season": 2025,
                "game_date": gd - timedelta(days=1),
                "home_team": "TOR",
                "away_team": "OTT",
                "home_score": 4,
                "away_score": 1,
                "game_state": "FINAL",
            },
            {
                "season": 2025,
                "game_date": gd - timedelta(days=2),
                "home_team": "OTT",
                "away_team": "TOR",
                "home_score": 1,
                "away_score": 3,
                "game_state": "FINAL",
            },
        ]
        df = _make_games_df(rows)
        ext = FatigueFeatureExtractor()
        features = ext.extract(game, df)
        # away_fatigue = 1/1 + 1/2 = 1.5, home_fatigue = 1/6 ~ 0.167
        # advantage = away - home = positive
        assert features["fatigue_advantage"] > 0.0
        assert features["away_fatigue_score"] > features["home_fatigue_score"]

    def test_games_last_14d_counts_correctly(self):
        """Verify 14-day window counts games appropriately."""
        gd = date(2025, 3, 20)
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": gd,
        }
        rows = []
        # 3 games within 7 days (Mar 13, 15, 17)
        for d in [date(2025, 3, 13), date(2025, 3, 15), date(2025, 3, 17)]:
            rows.append(
                {
                    "season": 2025,
                    "game_date": d,
                    "home_team": "BOS",
                    "away_team": "MTL",
                    "home_score": 3,
                    "away_score": 2,
                    "game_state": "FINAL",
                }
            )
        # 2 more games within 14 days but outside 7 (Mar 7, 9)
        for d in [date(2025, 3, 7), date(2025, 3, 9)]:
            rows.append(
                {
                    "season": 2025,
                    "game_date": d,
                    "home_team": "MTL",
                    "away_team": "BOS",
                    "home_score": 2,
                    "away_score": 3,
                    "game_state": "FINAL",
                }
            )
        df = _make_games_df(rows)
        ext = FatigueFeatureExtractor()
        features = ext.extract(game, df)
        assert features["home_games_last_7d"] == 3.0
        assert features["home_games_last_14d"] == 5.0

    def test_missing_game_date(self):
        """Returns all NaN when game has no game_date."""
        game = {"home_team": "BOS", "away_team": "TOR", "season": 2025}
        df = _make_games_df(
            [
                {
                    "season": 2025,
                    "game_date": date(2025, 3, 1),
                    "home_team": "BOS",
                    "away_team": "TOR",
                    "home_score": 3,
                    "away_score": 2,
                    "game_state": "FINAL",
                }
            ]
        )
        ext = FatigueFeatureExtractor()
        features = ext.extract(game, df)
        for key, val in features.items():
            assert math.isnan(val), f"{key} should be NaN when game_date is missing"

    def test_different_seasons_excluded(self):
        """Games from a different season should not count."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 3, 10),
        }
        rows = [
            # Same season -- should count
            {
                "season": 2025,
                "game_date": date(2025, 3, 8),
                "home_team": "BOS",
                "away_team": "MTL",
                "home_score": 3,
                "away_score": 2,
                "game_state": "FINAL",
            },
            # Different season -- should NOT count
            {
                "season": 2024,
                "game_date": date(2025, 3, 7),
                "home_team": "BOS",
                "away_team": "OTT",
                "home_score": 4,
                "away_score": 1,
                "game_state": "FINAL",
            },
        ]
        df = _make_games_df(rows)
        ext = FatigueFeatureExtractor()
        features = ext.extract(game, df)
        # Only the 2025 game counts
        assert features["home_games_last_7d"] == 1.0
        assert features["home_games_last_14d"] == 1.0
