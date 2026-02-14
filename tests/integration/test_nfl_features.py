"""Integration tests for individual NFL feature extractors against devdb01.

Each test hits the real PostgreSQL database to verify SQL correctness
and data availability.
"""

from __future__ import annotations

import math

import pytest

from sibyl.domains.nfl.db import NFLDatabase
from sibyl.domains.nfl.features.market_features import MarketFeatureExtractor
from sibyl.domains.nfl.features.opponent_features import OpponentFeatureExtractor
from sibyl.domains.nfl.features.play_features import PlayFeatureExtractor
from sibyl.domains.nfl.features.qbr_features import QBRFeatureExtractor
from sibyl.domains.nfl.features.situational_features import SituationalFeatureExtractor
from sibyl.domains.nfl.features.tracking_features import TrackingFeatureExtractor

from .conftest import TEST_AWAY, TEST_HOME, TEST_SEASON, TEST_WEEK


@pytest.mark.integration
class TestDatabaseConnectivity:
    """Verify basic database connectivity and data availability."""

    def test_db_connection(self, db: NFLDatabase) -> None:
        """SELECT 1 returns (1,)."""
        result = db.fetch_one("SELECT 1")
        assert result == (1,)

    def test_games_table_has_data(self, db: NFLDatabase) -> None:
        """games table has rows for TEST_SEASON."""
        result = db.fetch_one(
            "SELECT COUNT(*) FROM games WHERE season = %s", (TEST_SEASON,)
        )
        assert result is not None
        assert result[0] > 0, f"No games found for {TEST_SEASON}"

    def test_plays_table_has_data(self, db: NFLDatabase) -> None:
        """plays table has EPA data for TEST_SEASON."""
        result = db.fetch_one(
            """SELECT COUNT(*) FROM plays p
               JOIN games g ON p.game_id = g.game_id
               WHERE g.season = %s AND p.epa IS NOT NULL""",
            (TEST_SEASON,),
        )
        assert result is not None
        assert result[0] > 1000, f"Too few plays with EPA for {TEST_SEASON}"


@pytest.mark.integration
class TestPlayFeatures:
    """Integration tests for PlayFeatureExtractor."""

    def test_offensive_features(self, db: NFLDatabase) -> None:
        """extract_offensive returns >10 numeric features."""
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_offensive(TEST_HOME, TEST_SEASON, TEST_WEEK)
        assert len(features) > 10
        for k, v in features.items():
            assert isinstance(v, (int, float)), f"{k} is {type(v)}"

    def test_defensive_features(self, db: NFLDatabase) -> None:
        """extract_defensive returns >10 numeric features."""
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_defensive(TEST_HOME, TEST_SEASON, TEST_WEEK)
        assert len(features) > 10

    def test_turnover_luck(self, db: NFLDatabase) -> None:
        """extract_turnover_luck returns matchup-level features."""
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_turnover_luck(
            TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK
        )
        assert len(features) > 0


@pytest.mark.integration
class TestTrackingFeatures:
    """Integration tests for TrackingFeatureExtractor."""

    def test_tracking_returns_features(self, db: NFLDatabase) -> None:
        """extract returns features (may be NaN if no tracking data)."""
        extractor = TrackingFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_SEASON, TEST_WEEK)
        assert isinstance(features, dict)
        assert len(features) > 0


@pytest.mark.integration
class TestQBRFeatures:
    """Integration tests for QBRFeatureExtractor."""

    def test_qbr_returns_features(self, db: NFLDatabase) -> None:
        """extract returns features (may be NaN if no QBR data)."""
        extractor = QBRFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_SEASON, TEST_WEEK)
        assert isinstance(features, dict)
        assert len(features) > 0


@pytest.mark.integration
class TestOpponentFeatures:
    """Integration tests for OpponentFeatureExtractor."""

    def test_opponent_returns_60_plus_features(self, db: NFLDatabase) -> None:
        """extract returns ~60 features (7 DVOA + 15 SoV + 38 splits)."""
        extractor = OpponentFeatureExtractor(db)
        features = extractor.extract(
            TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK
        )
        assert len(features) >= 60
        # Spot-check a split feature was computed (not default 0.0)
        non_zero = sum(1 for v in features.values() if v != 0.0 and v != 0)
        assert non_zero > 10, "Too many features stuck at 0.0 — SQL may be broken"

    def test_opponent_all_numeric(self, db: NFLDatabase) -> None:
        """All opponent features are numeric, no NaN."""
        extractor = OpponentFeatureExtractor(db)
        features = extractor.extract(
            TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK
        )
        for k, v in features.items():
            assert isinstance(v, (int, float)), f"{k} is {type(v)}"
            assert not math.isnan(v), f"{k} is NaN"


@pytest.mark.integration
class TestSituationalFeatures:
    """Integration tests for SituationalFeatureExtractor."""

    def test_situational_returns_features(self, db: NFLDatabase) -> None:
        """extract returns features for a matchup."""
        extractor = SituationalFeatureExtractor(db)
        features = extractor.extract(
            TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK
        )
        assert isinstance(features, dict)
        assert len(features) > 0


@pytest.mark.integration
class TestMarketFeatures:
    """Integration tests for MarketFeatureExtractor."""

    def test_market_returns_features(self, db: NFLDatabase) -> None:
        """extract returns market features (may be NaN if no odds data)."""
        extractor = MarketFeatureExtractor(db)
        features = extractor.extract(
            TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK
        )
        assert isinstance(features, dict)
        assert len(features) > 0
