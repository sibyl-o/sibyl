"""Tests for market/line movement feature extraction.

This module tests extraction of betting line movement, sharp money indicators,
and consensus features from odds_history.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.nfl.features.market_features import MarketFeatureExtractor


@pytest.fixture
def mock_db() -> MagicMock:
    """Create a mock NFLDatabase instance."""
    db = MagicMock()
    return db


@pytest.fixture
def extractor(mock_db: MagicMock) -> MarketFeatureExtractor:
    """Create a MarketFeatureExtractor with mocked database."""
    return MarketFeatureExtractor(mock_db)


class TestMarketFeatureExtractor:
    """Test suite for MarketFeatureExtractor."""

    def test_initialization(self, mock_db: MagicMock) -> None:
        """Test extractor initializes correctly."""
        extractor = MarketFeatureExtractor(mock_db)
        assert extractor.db == mock_db
        assert extractor.SHARP_MOVEMENT_THRESHOLD == 1.5
        assert extractor.MIN_BOOKS_FOR_CONSENSUS == 3

    def test_extract_returns_expected_keys(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test that extract returns all 12 expected feature keys."""
        # Mock no odds data (returns defaults)
        mock_db.fetch_one.return_value = None

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # All 12 features
        assert "spread_movement" in features
        assert "total_movement" in features
        assert "spread_movement_pct" in features
        assert "movement_direction" in features
        assert "sharp_indicator" in features
        assert "reverse_line_move" in features
        assert "consensus_spread" in features
        assert "spread_dispersion" in features
        assert "total_dispersion" in features
        assert "books_count" in features
        assert "opening_consensus" in features
        assert "closing_vs_opening_consensus" in features

        assert len(features) == 12

    def test_feature_count(self, extractor: MarketFeatureExtractor, mock_db: MagicMock) -> None:
        """Test that exactly 12 features are returned."""
        mock_db.fetch_one.return_value = None

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        assert len(features) == 12

    def test_missing_odds_data_returns_defaults(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test that missing odds data returns default values."""
        # Mock no game found
        mock_db.fetch_one.return_value = None

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # Defaults from reference file
        assert features["spread_movement"] == 0.0
        assert features["total_movement"] == 0.0
        assert features["spread_movement_pct"] == 0.0
        assert features["movement_direction"] == 0.0
        assert features["sharp_indicator"] == 0.0
        assert features["reverse_line_move"] == 0.0
        assert features["consensus_spread"] == 0.0
        assert features["spread_dispersion"] == 0.5
        assert features["total_dispersion"] == 0.5
        assert features["books_count"] == 0.0
        assert features["opening_consensus"] == 0.0
        assert features["closing_vs_opening_consensus"] == 0.0

    def test_normal_spread_movement_calculation(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test spread movement is calculated correctly."""
        # Mock game_id lookup
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),  # game_id query
            # opening_consensus, opening_dispersion,
            # closing_consensus, closing_dispersion,
            # closing_total_consensus, total_dispersion,
            # avg_spread_movement, avg_total_movement,
            # books_count
            (-3.0, 0.3, -4.5, 0.2, 47.0, 1.5, -1.5, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # Spread moved from -3 to -4.5 = -1.5 movement (toward favorite)
        assert features["spread_movement"] == -1.5
        assert features["opening_consensus"] == -3.0
        assert features["consensus_spread"] == -4.5
        assert features["closing_vs_opening_consensus"] == -1.5
        assert features["books_count"] == 5.0

    def test_sharp_money_detection(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test sharp indicator flags large movements."""
        # Mock large movement (>1.5 pts)
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-3.0, 0.3, -5.0, 0.2, 47.0, 1.5, -2.0, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # abs(movement) = 2.0 > 1.5 threshold
        assert features["sharp_indicator"] == 1.0

    def test_small_movement_no_sharp_indicator(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test small movements don't trigger sharp indicator."""
        # Mock small movement (<1.5 pts)
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-3.0, 0.3, -3.5, 0.2, 47.0, 1.5, -0.5, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # abs(movement) = 0.5 < 1.5 threshold
        assert features["sharp_indicator"] == 0.0

    def test_reverse_line_move_detection(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test reverse line move requires movement + low dispersion + multiple books."""
        # Mock: 1.5pt movement, 0.3 dispersion (low), 5 books (enough)
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-3.0, 0.3, -4.5, 0.3, 47.0, 1.5, -1.5, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # abs(movement) = 1.5 >= 1.0, dispersion = 0.3 < 0.5, books = 5 >= 3
        assert features["reverse_line_move"] == 1.0

    def test_no_reverse_line_move_high_dispersion(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test reverse line move is 0 with high dispersion."""
        # Mock: 1.5pt movement, 0.6 dispersion (high), 5 books
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-3.0, 0.3, -4.5, 0.6, 47.0, 1.5, -1.5, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # dispersion = 0.6 >= 0.5, fails condition
        assert features["reverse_line_move"] == 0.0

    def test_no_reverse_line_move_few_books(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test reverse line move is 0 with few bookmakers."""
        # Mock: 1.5pt movement, 0.3 dispersion (low), 2 books (not enough)
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-3.0, 0.3, -4.5, 0.3, 47.0, 1.5, -1.5, 0.5, 2),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # books_count = 2 < 3, fails condition
        assert features["reverse_line_move"] == 0.0

    def test_movement_direction_positive(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test movement_direction = +1 when spread moves toward underdog."""
        # Mock: spread moved from -3 to -2 (+1.0 movement)
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-3.0, 0.3, -2.0, 0.2, 47.0, 1.5, 1.0, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # movement > 0.25, direction = +1
        assert features["movement_direction"] == 1.0

    def test_movement_direction_negative(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test movement_direction = -1 when spread moves toward favorite."""
        # Mock: spread moved from -3 to -4.5 (-1.5 movement)
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-3.0, 0.3, -4.5, 0.2, 47.0, 1.5, -1.5, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # movement < -0.25, direction = -1
        assert features["movement_direction"] == -1.0

    def test_movement_direction_zero(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test movement_direction = 0 for small movements."""
        # Mock: spread moved from -3 to -3.2 (-0.2 movement)
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-3.0, 0.3, -3.2, 0.2, 47.0, 1.5, -0.2, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # abs(movement) = 0.2 < 0.25, direction = 0
        assert features["movement_direction"] == 0.0

    def test_spread_movement_pct_calculation(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test spread_movement_pct is normalized by opening line."""
        # Mock: opened -4, closed -6, movement = -2
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-4.0, 0.3, -6.0, 0.2, 47.0, 1.5, -2.0, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # movement_pct = -2.0 / abs(-4.0) = -0.5 (50% increase)
        assert features["spread_movement_pct"] == -0.5

    def test_spread_movement_pct_zero_for_small_opening(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test spread_movement_pct is 0.0 when opening line is near zero."""
        # Mock: opened -0.5 (pick'em), closed -1.0
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-0.5, 0.3, -1.0, 0.2, 47.0, 1.5, -0.5, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        # abs(opening) = 0.5 <= 0.5 threshold, pct = 0.0
        assert features["spread_movement_pct"] == 0.0

    def test_all_features_are_floats(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test that all feature values are numeric (float)."""
        mock_db.fetch_one.side_effect = [
            ("2024_10_KC_BUF",),
            (-3.0, 0.3, -4.5, 0.2, 47.0, 1.5, -1.5, 0.5, 5),
        ]

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        for key, value in features.items():
            assert isinstance(value, (int, float)), f"{key} is not numeric: {type(value)}"


class TestMarketFeatureNames:
    """Test feature naming conventions."""

    def test_feature_names_match_specification(
        self,
        extractor: MarketFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test that feature names match the spec exactly."""
        mock_db.fetch_one.return_value = None

        features = extractor.extract(home_team="KC", away_team="BUF", season=2024, week=10)

        expected_features = [
            "spread_movement",
            "total_movement",
            "spread_movement_pct",
            "movement_direction",
            "sharp_indicator",
            "reverse_line_move",
            "consensus_spread",
            "spread_dispersion",
            "total_dispersion",
            "books_count",
            "opening_consensus",
            "closing_vs_opening_consensus",
        ]

        for feat in expected_features:
            assert feat in features
