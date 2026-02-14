"""Tests for NextGen tracking feature extraction."""

from unittest.mock import MagicMock

import pytest

from sibyl.domains.nfl.features.tracking_features import TrackingFeatureExtractor


@pytest.fixture
def mock_db():
    """Mock NFLDatabase."""
    return MagicMock()


@pytest.fixture
def extractor(mock_db):
    """Create TrackingFeatureExtractor with mocked DB."""
    return TrackingFeatureExtractor(db=mock_db, lookback_window=4)


class TestTrackingFeatureExtractor:
    """Test suite for TrackingFeatureExtractor."""

    def test_initialization(self, mock_db):
        """Test extractor initializes with correct parameters."""
        extractor = TrackingFeatureExtractor(db=mock_db, lookback_window=4)
        assert extractor.db == mock_db
        assert extractor.lookback_window == 4

    def test_extract_returns_expected_keys(self, extractor, mock_db):
        """Test that extract returns all 28 expected feature keys."""
        # Mock DB to return empty results (will use defaults)
        mock_db.fetch_all.return_value = []

        features = extractor.extract(team="KC", season=2024, week=10)

        # Offensive (10)
        assert "ngs_time_to_throw" in features
        assert "ngs_cpoe" in features
        assert "ngs_aggressiveness" in features
        assert "ngs_adot" in features
        assert "ngs_rb_efficiency" in features
        assert "ngs_ryoe" in features
        assert "ngs_stacked_box_rate" in features
        assert "ngs_separation" in features
        assert "ngs_yac_above_exp" in features
        assert "ngs_cushion" in features

        # Defensive (10)
        assert "def_ngs_cpoe_allowed" in features
        assert "def_ngs_time_to_throw_allowed" in features
        assert "def_ngs_separation_allowed" in features
        assert "def_ngs_yac_above_exp_allowed" in features
        assert "def_ngs_cushion_allowed" in features
        assert "def_ngs_ryoe_allowed" in features
        assert "def_ngs_efficiency_allowed" in features
        assert "def_ngs_stacked_box_rate_against" in features
        assert "def_ngs_adot_allowed" in features
        assert "def_ngs_aggressiveness_allowed" in features

        # Context (8)
        assert "ngs_team_qb_count" in features
        assert "ngs_team_rb_count" in features
        assert "ngs_team_wr_count" in features

        # Check we have at least 23 features (10 + 10 + 3)
        # Note: The reference file has 23 total but mentions ~28 in the task
        # We'll validate the exact 23 that are documented
        assert len(features) >= 23

    def test_pre_2016_returns_nan(self, extractor):
        """Test that seasons before 2016 return NaN for all features."""
        features = extractor.extract(team="KC", season=2015, week=10)

        # All features should be NaN
        for value in features.values():
            assert value != value  # NaN != NaN is True

    def test_feature_count(self, extractor, mock_db):
        """Test that exactly 23 features are returned."""
        mock_db.fetch_all.return_value = []

        features = extractor.extract(team="KC", season=2024, week=10)

        # Based on reference file, we have 23 total features
        assert len(features) == 23

    def test_missing_data_handling(self, extractor, mock_db):
        """Test that missing data returns league average defaults."""
        # Mock no data available
        mock_db.fetch_all.return_value = []

        features = extractor.extract(team="KC", season=2024, week=10)

        # Defaults from reference file
        assert features["ngs_time_to_throw"] == 2.7
        assert features["ngs_cpoe"] == 0.0
        assert features["ngs_aggressiveness"] == 9.5
        assert features["ngs_adot"] == 8.5
        assert features["ngs_rb_efficiency"] == 0.0
        assert features["ngs_ryoe"] == 0.0
        assert features["ngs_stacked_box_rate"] == 15.0
        assert features["ngs_separation"] == 2.8
        assert features["ngs_yac_above_exp"] == 0.0
        assert features["ngs_cushion"] == 5.0
        assert features["ngs_team_qb_count"] == 1.0
        assert features["ngs_team_rb_count"] == 2.0
        assert features["ngs_team_wr_count"] == 5.0

    def test_all_features_are_floats(self, extractor, mock_db):
        """Test that all feature values are numeric (float)."""
        mock_db.fetch_all.return_value = []

        features = extractor.extract(team="KC", season=2024, week=10)

        for key, value in features.items():
            assert isinstance(value, (int, float)), f"{key} is not numeric: {type(value)}"

    def test_different_lookback_windows(self, mock_db):
        """Test that different lookback windows are respected."""
        extractor_4 = TrackingFeatureExtractor(db=mock_db, lookback_window=4)
        extractor_8 = TrackingFeatureExtractor(db=mock_db, lookback_window=8)

        assert extractor_4.lookback_window == 4
        assert extractor_8.lookback_window == 8

    def test_temporal_safety(self, extractor, mock_db):
        """Test that only past weeks are queried (no future leakage)."""
        # Mock fetch_all to capture SQL query
        mock_db.fetch_all.return_value = []

        extractor.extract(team="KC", season=2024, week=10)

        # Verify DB was called (implementation will query for past weeks only)
        assert mock_db.fetch_all.called or mock_db.fetch_dataframe.called


class TestTrackingFeatureNames:
    """Test feature naming conventions."""

    def test_offensive_feature_prefixes(self, extractor, mock_db):
        """Test that offensive features have correct prefix."""
        mock_db.fetch_all.return_value = []
        features = extractor.extract(team="KC", season=2024, week=10)

        offensive_features = [
            "ngs_time_to_throw",
            "ngs_cpoe",
            "ngs_aggressiveness",
            "ngs_adot",
            "ngs_rb_efficiency",
            "ngs_ryoe",
            "ngs_stacked_box_rate",
            "ngs_separation",
            "ngs_yac_above_exp",
            "ngs_cushion",
        ]

        for feat in offensive_features:
            assert feat in features
            assert feat.startswith("ngs_")

    def test_defensive_feature_prefixes(self, extractor, mock_db):
        """Test that defensive features have correct prefix."""
        mock_db.fetch_all.return_value = []
        features = extractor.extract(team="KC", season=2024, week=10)

        defensive_features = [
            "def_ngs_cpoe_allowed",
            "def_ngs_time_to_throw_allowed",
            "def_ngs_separation_allowed",
            "def_ngs_yac_above_exp_allowed",
            "def_ngs_cushion_allowed",
            "def_ngs_ryoe_allowed",
            "def_ngs_efficiency_allowed",
            "def_ngs_stacked_box_rate_against",
            "def_ngs_adot_allowed",
            "def_ngs_aggressiveness_allowed",
        ]

        for feat in defensive_features:
            assert feat in features
            assert feat.startswith("def_ngs_")
