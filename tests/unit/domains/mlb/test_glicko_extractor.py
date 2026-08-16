"""Tests for MLB Glicko-2 feature extractor."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.mlb.features.glicko import Glicko2FeatureExtractor

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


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
    """A handful of completed games before Jul 10 for NYY and BOS."""
    rows = [
        {
            "game_id": 1,
            "season": 2025,
            "game_date": date(2025, 7, 1),
            "home_team": "NYY",
            "away_team": "TBR",
            "home_score": 5,
            "away_score": 3,
            "status": "Final",
        },
        {
            "game_id": 2,
            "season": 2025,
            "game_date": date(2025, 7, 2),
            "home_team": "BOS",
            "away_team": "BAL",
            "home_score": 2,
            "away_score": 4,
            "status": "Final",
        },
        {
            "game_id": 3,
            "season": 2025,
            "game_date": date(2025, 7, 3),
            "home_team": "NYY",
            "away_team": "BOS",
            "home_score": 6,
            "away_score": 1,
            "status": "Final",
        },
        {
            "game_id": 4,
            "season": 2025,
            "game_date": date(2025, 7, 5),
            "home_team": "BOS",
            "away_team": "NYY",
            "home_score": 3,
            "away_score": 2,
            "status": "Final",
        },
        {
            "game_id": 5,
            "season": 2025,
            "game_date": date(2025, 7, 7),
            "home_team": "NYY",
            "away_team": "TBR",
            "home_score": 4,
            "away_score": 1,
            "status": "Final",
        },
    ]
    return pd.DataFrame(rows)


class TestGlicko2FeatureExtractor:
    """Test suite for MLB Glicko-2 sub-extractor."""

    def test_basic_extraction_returns_all_features(self, sample_game, games_df):
        """All 7 features are present in the output dict."""
        ext = Glicko2FeatureExtractor()
        features = ext.extract(sample_game, games_df)
        expected_keys = {
            "home_glicko_rating",
            "away_glicko_rating",
            "glicko_rating_diff",
            "home_glicko_rd",
            "away_glicko_rd",
            "glicko_win_prob",
            "glicko_rd_diff",
        }
        assert set(features.keys()) == expected_keys

    def test_rating_diff_computed_correctly(self, sample_game, games_df):
        """glicko_rating_diff == home - away."""
        ext = Glicko2FeatureExtractor()
        features = ext.extract(sample_game, games_df)
        expected_diff = features["home_glicko_rating"] - features["away_glicko_rating"]
        assert features["glicko_rating_diff"] == pytest.approx(expected_diff)

    def test_win_probability_in_range(self, sample_game, games_df):
        """Win probability must be in [0, 1]."""
        ext = Glicko2FeatureExtractor()
        features = ext.extract(sample_game, games_df)
        assert 0.0 <= features["glicko_win_prob"] <= 1.0

    def test_default_ratings_when_no_prior_games(self):
        """Teams with no prior games get default 1500 rating."""
        game = {
            "home_team": "SEA",
            "away_team": "LAA",
            "season": 2025,
            "game_date": date(2025, 4, 1),
        }
        # games_df has games but not for SEA or LAA — they're still in
        # there so the DF isn't empty, triggering the normal path.
        games_df = pd.DataFrame(
            [
                {
                    "game_id": 100,
                    "season": 2025,
                    "game_date": date(2025, 3, 30),
                    "home_team": "NYY",
                    "away_team": "BOS",
                    "home_score": 5,
                    "away_score": 3,
                    "status": "Final",
                }
            ]
        )
        ext = Glicko2FeatureExtractor()
        features = ext.extract(game, games_df)
        assert features["home_glicko_rating"] == pytest.approx(1500.0)
        assert features["away_glicko_rating"] == pytest.approx(1500.0)
        assert features["glicko_rating_diff"] == pytest.approx(0.0)

    def test_ratings_update_after_games(self, sample_game, games_df):
        """NYY won 3 of 4 relevant games → rating should be above 1500."""
        ext = Glicko2FeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # NYY won game 1 (vs TBR), game 3 (vs BOS), game 5 (vs TBR),
        # lost game 4 (at BOS).  Net positive → above 1500.
        assert features["home_glicko_rating"] > 1500.0
        # NYY should be rated higher than BOS overall (3W-1L vs 1W-2L)
        assert features["home_glicko_rating"] > features["away_glicko_rating"]
        # Ratings should have moved from default
        assert features["home_glicko_rating"] != 1500.0
        assert features["away_glicko_rating"] != 1500.0

    def test_caching_reuses_system(self, sample_game, games_df):
        """Second call with same game_date should hit cache and produce same results."""
        ext = Glicko2FeatureExtractor()
        f1 = ext.extract(sample_game, games_df)

        # Same game date, different matchup but same history
        game2 = {
            "home_team": "NYY",
            "away_team": "TBR",
            "season": 2025,
            "game_date": date(2025, 7, 10),
        }
        f2 = ext.extract(game2, games_df)

        # NYY rating should be the same in both calls
        assert f1["home_glicko_rating"] == pytest.approx(f2["home_glicko_rating"])
        # Cache should have been populated
        assert len(ext._cache) >= 1

    def test_home_advantage_affects_win_prob(self):
        """Home team should have >50% win prob against equally rated opponent."""
        game = {
            "home_team": "SEA",
            "away_team": "LAA",
            "season": 2025,
            "game_date": date(2025, 4, 1),
        }
        # Use a DF with other teams so it's not empty but SEA/LAA stay at defaults
        games_df = pd.DataFrame(
            [
                {
                    "game_id": 200,
                    "season": 2025,
                    "game_date": date(2025, 3, 28),
                    "home_team": "NYY",
                    "away_team": "BOS",
                    "home_score": 3,
                    "away_score": 2,
                    "status": "Final",
                }
            ]
        )
        ext = Glicko2FeatureExtractor()
        features = ext.extract(game, games_df)
        # Equal ratings + home advantage → home win_prob > 0.5
        assert features["glicko_win_prob"] > 0.5

    def test_rd_decreases_after_games(self, sample_game, games_df):
        """Rating deviation should decrease from default after games are played."""
        ext = Glicko2FeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # Default RD is 350.  After several games, it should shrink.
        assert features["home_glicko_rd"] < 350.0
        assert features["away_glicko_rd"] < 350.0

    def test_empty_games_df_returns_defaults(self):
        """Empty games_df → all features at default / NaN."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 10),
        }
        ext = Glicko2FeatureExtractor()
        features = ext.extract(game, pd.DataFrame())
        # Should get NaN defaults from the early-return branch
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_none_games_df_returns_nan(self, sample_game):
        """None games_df → NaN features."""
        ext = Glicko2FeatureExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_feature_names_count_and_no_duplicates(self):
        """_feature_names() returns exactly 7 unique names."""
        ext = Glicko2FeatureExtractor()
        names = ext._feature_names()
        assert len(names) == 7
        assert len(set(names)) == 7

    def test_point_in_time_only_prior_games(self):
        """Games on or after the current game_date must not be processed."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 5),
        }
        rows = [
            # Before game_date — should be processed
            {
                "game_id": 1,
                "season": 2025,
                "game_date": date(2025, 7, 1),
                "home_team": "NYY",
                "away_team": "TBR",
                "home_score": 10,
                "away_score": 0,
                "status": "Final",
            },
            # Same date — must NOT be processed
            {
                "game_id": 2,
                "season": 2025,
                "game_date": date(2025, 7, 5),
                "home_team": "NYY",
                "away_team": "BAL",
                "home_score": 10,
                "away_score": 0,
                "status": "Final",
            },
            # After game_date — must NOT be processed
            {
                "game_id": 3,
                "season": 2025,
                "game_date": date(2025, 7, 8),
                "home_team": "NYY",
                "away_team": "BOS",
                "home_score": 10,
                "away_score": 0,
                "status": "Final",
            },
        ]
        games_df = pd.DataFrame(rows)

        ext = Glicko2FeatureExtractor()
        features = ext.extract(game, games_df)

        # Only 1 game processed (game_id=1).  NYY should be above 1500
        # but not as inflated as if all 3 games counted.
        assert features["home_glicko_rating"] > 1500.0

        # Extract again from a later date that includes game_id 2 and 3
        game_later = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 15),
        }
        features_later = ext.extract(game_later, games_df)
        # More wins processed → higher rating
        assert features_later["home_glicko_rating"] > features["home_glicko_rating"]

    def test_cross_season_isolation(self):
        """Different seasons should not mix — each season filters independently."""
        rows = [
            # 2024 game: NYY wins big
            {
                "game_id": 10,
                "season": 2024,
                "game_date": date(2024, 9, 20),
                "home_team": "NYY",
                "away_team": "BOS",
                "home_score": 10,
                "away_score": 0,
                "status": "Final",
            },
            # 2025 game: NYY loses
            {
                "game_id": 20,
                "season": 2025,
                "game_date": date(2025, 4, 5),
                "home_team": "NYY",
                "away_team": "BOS",
                "home_score": 0,
                "away_score": 5,
                "status": "Final",
            },
        ]
        games_df = pd.DataFrame(rows)

        # Ask for a 2025 game — should only see 2025 data
        game_2025 = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 4, 10),
        }
        ext = Glicko2FeatureExtractor()
        f_2025 = ext.extract(game_2025, games_df)

        # NYY lost the only 2025 game → rating below 1500
        assert f_2025["home_glicko_rating"] < 1500.0

        # Ask for a 2024 game — should only see 2024 data
        game_2024 = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2024,
            "game_date": date(2024, 9, 25),
        }
        f_2024 = ext.extract(game_2024, games_df)

        # NYY won the only 2024 game → rating above 1500
        assert f_2024["home_glicko_rating"] > 1500.0

    def test_rd_diff_sign_convention(self, sample_game, games_df):
        """glicko_rd_diff == away_rd - home_rd."""
        ext = Glicko2FeatureExtractor()
        features = ext.extract(sample_game, games_df)
        expected = features["away_glicko_rd"] - features["home_glicko_rd"]
        assert features["glicko_rd_diff"] == pytest.approx(expected)

    def test_non_final_games_excluded(self):
        """Games with status != 'Final' should not affect ratings."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 10),
        }
        rows = [
            {
                "game_id": 1,
                "season": 2025,
                "game_date": date(2025, 7, 1),
                "home_team": "NYY",
                "away_team": "BOS",
                "home_score": 10,
                "away_score": 0,
                "status": "Postponed",
            },
            {
                "game_id": 2,
                "season": 2025,
                "game_date": date(2025, 7, 2),
                "home_team": "NYY",
                "away_team": "BOS",
                "home_score": 10,
                "away_score": 0,
                "status": "Scheduled",
            },
        ]
        games_df = pd.DataFrame(rows)
        ext = Glicko2FeatureExtractor()
        features = ext.extract(game, games_df)
        # No Final games → default ratings
        assert features["home_glicko_rating"] == pytest.approx(1500.0)
        assert features["away_glicko_rating"] == pytest.approx(1500.0)

    def test_win_prob_favors_stronger_team(self):
        """After one team wins several games, win prob should favor them."""
        rows = [
            {
                "game_id": i,
                "season": 2025,
                "game_date": date(2025, 5, i),
                "home_team": "NYY",
                "away_team": "BOS",
                "home_score": 5,
                "away_score": 2,
                "status": "Final",
            }
            for i in range(1, 8)
        ]
        games_df = pd.DataFrame(rows)
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 5, 15),
        }
        ext = Glicko2FeatureExtractor()
        features = ext.extract(game, games_df)
        # NYY won 7 straight at home → strongly favored
        assert features["glicko_win_prob"] > 0.7

    # -----------------------------------------------------------------------
    # Cache key: date-only (correctness hygiene shipped with OPS #2845 —
    # not the timeout's root cause; MLB seasons don't overlap in date, so
    # the old (season, date) key almost never missed in practice)
    # -----------------------------------------------------------------------

    def test_cross_season_same_prior_date_shares_cache(self):
        """Games from different seasons whose histories end on the same date
        must share one cache entry (date-only key), not create two separate
        entries.  Under the old (season, date) key this cross-season boundary
        case — a new-season game whose history still ends on the previous
        season's final date — forced two full Glicko replays instead of one.
        (A rare boundary case, since MLB seasons don't overlap in date.)"""
        shared_prior_game = {
            "game_id": 1,
            "season": 2025,
            "game_date": date(2025, 9, 1),
            "home_team": "NYY",
            "away_team": "BOS",
            "home_score": 5,
            "away_score": 3,
            "status": "Final",
        }
        games_df = pd.DataFrame([shared_prior_game])

        # game_A is in season 2025 played on 2025-09-05 → history ends 2025-09-01
        game_a = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 9, 5),
        }
        # game_B is in season 2026 played on 2026-04-01 → same games_df
        # so history also ends 2025-09-01
        game_b = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2026,
            "game_date": date(2026, 4, 1),
        }

        ext = Glicko2FeatureExtractor()
        fa = ext.extract(game_a, games_df)
        fb = ext.extract(game_b, games_df)

        # Both see the same prior game → same Glicko state → same ratings
        assert fa["home_glicko_rating"] == pytest.approx(fb["home_glicko_rating"])
        assert fa["away_glicko_rating"] == pytest.approx(fb["away_glicko_rating"])

        # Only ONE cache entry (date-only key), not two (season-date key)
        assert len(ext._cache) == 1
