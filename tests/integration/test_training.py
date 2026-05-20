"""Integration tests for trainer and backtest DB query seams.

Tests the database query methods without running full model training.
Full backtest is too slow for integration tests — we validate the
query boundaries, data shapes, and thread safety.
"""

from __future__ import annotations

import pytest

from sibyl.domains.nfl.backtest import NFLBacktester
from sibyl.domains.nfl.db import NFLDatabase
from sibyl.domains.nfl.trainer import NFLModelTrainer


@pytest.mark.integration
class TestTrainerIntegration:
    """Test trainer DB queries without running full training."""

    def test_query_completed_games(self, db: NFLDatabase) -> None:
        """_query_completed_games returns >200 games for 2024 with non-null scores."""
        trainer = NFLModelTrainer(db)
        df = trainer._query_completed_games([2024])

        assert not df.empty, "No completed games found for 2024"
        assert len(df) > 200, f"Expected >200 completed REG games, got {len(df)}"

        # All scores should be non-null (query filters for this)
        assert df["home_score"].notna().all(), "home_score has nulls"
        assert df["away_score"].notna().all(), "away_score has nulls"

        # Required columns present
        required = {
            "game_id",
            "season",
            "week",
            "home_team",
            "away_team",
            "home_score",
            "away_score",
        }
        assert required.issubset(set(df.columns)), f"Missing columns: {required - set(df.columns)}"

    def test_feature_extraction_batch_small(self, db: NFLDatabase) -> None:
        """Extract features for 5 games — verify all return >100 features."""
        trainer = NFLModelTrainer(db)
        df = trainer._query_completed_games([2024])

        if df.empty:
            pytest.skip("No completed games for 2024")

        # Take first 5 games for a fast test
        small_df = df.head(5).copy()

        features_df = trainer._extract_features_batch(small_df)

        assert len(features_df) == len(small_df), (
            f"Expected {len(small_df)} rows, got {len(features_df)}"
        )
        assert features_df.shape[1] > 100, f"Expected >100 features, got {features_df.shape[1]}"

        # No row should be all-NaN (indicates total extraction failure)
        all_nan_rows = features_df.isna().all(axis=1).sum()
        assert all_nan_rows == 0, f"{all_nan_rows} games had all-NaN features"

    def test_parallel_extraction_thread_safety(self, db: NFLDatabase) -> None:
        """Extract 10 games in parallel — verify no crashes or pool exhaustion.

        This tests the ThreadPoolExecutor + ThreadedConnectionPool interaction.
        """
        trainer = NFLModelTrainer(db)
        df = trainer._query_completed_games([2024])

        if df.empty:
            pytest.skip("No completed games for 2024")

        # 10 games exercises parallel paths without being too slow
        test_df = df.head(10).copy()
        features_df = trainer._extract_features_batch(test_df)

        assert len(features_df) == len(test_df), (
            f"Thread-safety issue: expected {len(test_df)} rows, got {len(features_df)}"
        )

        # Verify the pool still works after parallel extraction
        result = db.fetch_one("SELECT 1")
        assert result == (1,), "Connection pool corrupted after parallel extraction"


@pytest.mark.integration
class TestBacktestIntegration:
    """Test backtest DB queries without running full train+predict."""

    @pytest.mark.xfail(
        reason=(
            "Needs ≥3 seasons loaded; F8's minimal seed loads only 2024. "
            "Extend ci_seed_nfl_minimal.R to accept --season multiple "
            "(or pass a YEARS env list) before this expects 2022-2024."
        ),
        strict=False,
    )
    def test_available_seasons(self, db: NFLDatabase) -> None:
        """_available_seasons returns seasons with real data (at least 2022-2024)."""
        bt = NFLBacktester(db)
        seasons = bt._available_seasons()

        assert len(seasons) >= 3, f"Expected >=3 seasons, got {seasons}"
        assert 2022 in seasons, f"2022 not in available seasons: {seasons}"
        assert 2023 in seasons, f"2023 not in available seasons: {seasons}"
        assert 2024 in seasons, f"2024 not in available seasons: {seasons}"

        # Seasons should be sorted
        assert seasons == sorted(seasons), f"Seasons not sorted: {seasons}"

    def test_fetch_test_games(self, db: NFLDatabase) -> None:
        """_fetch_test_games returns 2024 games with closing lines."""
        bt = NFLBacktester(db)
        df = bt._fetch_test_games(2024)

        assert not df.empty, "No test games found for 2024"
        assert len(df) > 200, f"Expected >200 games for 2024, got {len(df)}"

        # Required columns
        required = {
            "game_id",
            "season",
            "week",
            "home_team",
            "away_team",
            "home_score",
            "away_score",
            "spread_close",
            "total_close",
        }
        assert required.issubset(set(df.columns)), f"Missing columns: {required - set(df.columns)}"

        # At least some games should have closing lines (odds_history populated)
        has_spread = df["spread_close"].notna().sum()
        assert has_spread > 100, (
            f"Only {has_spread} games have spread_close — odds_history may not be joined properly"
        )
