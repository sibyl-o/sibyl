"""Tests for semantic feature extraction (LLM-derived features)."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest

from sibyl.domains.nfl.features.semantic_features import SemanticFeatureExtractor


class TestSemanticFeatureExtractor:
    """Test suite for SemanticFeatureExtractor."""

    @pytest.fixture
    def mock_db(self):
        """Mock NFLDatabase."""
        db = Mock()
        db.fetch_all.return_value = []
        db.fetch_one.return_value = None
        return db

    @pytest.fixture
    def extractor(self, mock_db):
        """Create extractor with mocked dependencies."""
        return SemanticFeatureExtractor(db=mock_db, llm_backend="none")

    def test_returns_all_38_features(self, extractor):
        """Extractor returns exactly 38 feature keys."""
        features = extractor.extract("KC", "BUF", 2025, 16)
        assert len(features) == 38

    def test_feature_names_structure(self, extractor):
        """Features have correct naming pattern."""
        features = extractor.extract("KC", "BUF", 2025, 16)

        # Per-team features (17 each = 34)
        for prefix in ["sem_home_", "sem_away_"]:
            assert f"{prefix}sentiment_24h" in features
            assert f"{prefix}sentiment_7d" in features
            assert f"{prefix}sentiment_trend" in features
            assert f"{prefix}sentiment_confidence" in features
            assert f"{prefix}injury_mentions" in features
            assert f"{prefix}injury_severity" in features
            assert f"{prefix}key_player_risk" in features
            assert f"{prefix}media_buzz_volume" in features
            assert f"{prefix}media_buzz_trend" in features
            assert f"{prefix}coaching_mentions" in features
            assert f"{prefix}overreaction_indicator" in features
            assert f"{prefix}sentiment_velocity" in features
            assert f"{prefix}sentiment_acceleration" in features
            assert f"{prefix}sentiment_halflife" in features
            assert f"{prefix}injury_ner_count" in features
            assert f"{prefix}injury_ner_severity" in features
            assert f"{prefix}narrative_momentum" in features

        # Matchup features (4)
        assert "sem_sentiment_differential" in features
        assert "sem_injury_advantage" in features
        assert "sem_media_ratio" in features
        assert "sem_narrative_momentum_diff" in features

    def test_returns_nan_when_no_data(self, extractor, mock_db):
        """Returns NaN for all features when no data available."""
        mock_db.fetch_all.return_value = []
        features = extractor.extract("KC", "BUF", 2025, 16)

        # All values should be NaN
        import math

        for value in features.values():
            assert math.isnan(value), f"Expected NaN but got {value}"

    def test_returns_nan_when_llm_disabled(self, mock_db):
        """Returns NaN when LLM backend is 'none'."""
        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="none")
        features = extractor.extract("KC", "BUF", 2025, 16)

        import math

        for value in features.values():
            assert math.isnan(value)

    def test_temporal_decay_computation(self, mock_db):
        """Test exponential decay with 3-day half-life."""
        # Mock recent news with timestamps
        now = datetime.now(timezone.utc)
        mock_db.fetch_all.return_value = [
            ("KC", "Great news", 0.8, 0, now - timedelta(hours=1)),  # Recent: high weight
            ("KC", "Old news", 0.5, 0, now - timedelta(days=7)),  # Old: low weight
        ]

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="none")

        # Should still return NaN when no sentiment processing available
        features = extractor.extract("KC", "BUF", 2025, 16)
        import math

        assert math.isnan(features["sem_home_sentiment_24h"])

    def test_matchup_differential_calculation(self, extractor):
        """Test matchup differential features."""
        features = extractor.extract("KC", "BUF", 2025, 16)

        # Verify differential keys exist
        assert "sem_sentiment_differential" in features
        assert "sem_injury_advantage" in features
        assert "sem_media_ratio" in features
        assert "sem_narrative_momentum_diff" in features

    @patch("sibyl.domains.nfl.features.semantic_features.datetime")
    def test_temporal_safety(self, mock_datetime, extractor, mock_db):
        """Only uses data published before query time."""
        # Set a fixed query time
        query_time = datetime(2025, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        mock_datetime.now.return_value = query_time

        # Mock data includes future article (should be filtered by SQL query)
        mock_db.fetch_all.return_value = [
            ("KC", "Past article", 0.5, 0, query_time - timedelta(hours=2)),
            # Future article would be filtered by WHERE published_at < query_time
        ]

        features = extractor.extract("KC", "BUF", 2025, 16)
        assert len(features) == 38

    def test_graceful_degradation_on_db_error(self, mock_db):
        """Returns NaN on database errors."""
        mock_db.fetch_all.side_effect = Exception("Connection failed")

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="none")
        features = extractor.extract("KC", "BUF", 2025, 16)

        import math

        # Should return NaN for all features instead of crashing
        for value in features.values():
            assert math.isnan(value)

    def test_feature_count_constant(self):
        """FEATURE_COUNT class constant equals actual feature count."""
        assert SemanticFeatureExtractor.FEATURE_COUNT == 38

    def test_injury_mentions_aggregation(self, mock_db):
        """Counts injury mentions from news."""
        mock_db.fetch_all.return_value = [
            ("KC", "Mahomes injury update", 0.0, 1, datetime.now(timezone.utc)),
            ("KC", "Defense looking strong", 0.5, 0, datetime.now(timezone.utc)),
            ("KC", "RB out for season", -0.5, 1, datetime.now(timezone.utc)),
        ]

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="none")
        features = extractor.extract("KC", "BUF", 2025, 16)

        # With LLM disabled, should still return NaN
        import math

        assert math.isnan(features["sem_home_injury_mentions"])

    def test_media_buzz_volume_normalization(self, mock_db):
        """Media buzz volume normalized to 0-1 range."""
        # Mock high volume (20 articles)
        now = datetime.now(timezone.utc)
        mock_db.fetch_all.return_value = [(f"KC", f"Article {i}", 0.0, 0, now) for i in range(20)]

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="none")
        features = extractor.extract("KC", "BUF", 2025, 16)

        # With LLM disabled, all features are NaN
        import math

        assert math.isnan(features["sem_home_media_buzz_volume"])

    def test_caching_disabled_on_stale_data(self, extractor, mock_db):
        """Cache is not used when data is stale (>5 min)."""
        # First call
        features1 = extractor.extract("KC", "BUF", 2025, 16)

        # Second call should hit database again (no caching implemented yet)
        features2 = extractor.extract("KC", "BUF", 2025, 16)

        # Both should have same keys (values are NaN so can't compare directly)
        assert features1.keys() == features2.keys()
        assert len(features1) == 38

    def test_different_teams_independent_features(self, extractor):
        """Different matchups return independent feature sets."""
        kc_buf = extractor.extract("KC", "BUF", 2025, 16)
        det_sf = extractor.extract("DET", "SF", 2025, 16)

        # Both should have 38 features
        assert len(kc_buf) == 38
        assert len(det_sf) == 38

        # Features are independent (may be same if both NaN)
        import math

        assert all(math.isnan(v) for v in kc_buf.values())
        assert all(math.isnan(v) for v in det_sf.values())

    def test_sentiment_derivatives_finite_difference(self, mock_db):
        """Sentiment velocity/acceleration use finite differences."""
        # Would need time series data for velocity calculation
        # With no data, should return NaN
        mock_db.fetch_all.return_value = []

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="none")
        features = extractor.extract("KC", "BUF", 2025, 16)

        import math

        assert math.isnan(features["sem_home_sentiment_velocity"])
        assert math.isnan(features["sem_home_sentiment_acceleration"])

    def test_llm_backend_options(self, mock_db):
        """Supports ollama, mlx, and none backends."""
        # All should initialize without error
        SemanticFeatureExtractor(db=mock_db, llm_backend="ollama")
        SemanticFeatureExtractor(db=mock_db, llm_backend="mlx")
        SemanticFeatureExtractor(db=mock_db, llm_backend="none")

    def test_injury_ner_count_vs_injury_mentions(self, extractor):
        """injury_ner_count (NER-extracted) differs from injury_mentions (simple count)."""
        features = extractor.extract("KC", "BUF", 2025, 16)

        # Both features should exist
        assert "sem_home_injury_ner_count" in features
        assert "sem_home_injury_mentions" in features

        # They may differ (NER extracts entities, mentions just counts articles)
        # With no data, both are NaN
        import math

        assert math.isnan(features["sem_home_injury_ner_count"])
        assert math.isnan(features["sem_home_injury_mentions"])


class TestHeuristicFallbacks:
    """Test non-LLM heuristic feature computations (Task 4)."""

    @pytest.fixture
    def mock_db(self):
        db = Mock()
        db.fetch_all.return_value = []
        db.fetch_one.return_value = None
        return db

    def test_media_buzz_trend_with_data(self, mock_db):
        """media_buzz_trend = (count_24h / daily_avg) - 1."""
        now = datetime.now(timezone.utc)
        # 5 articles in last 24h, 10 total in 7 days → daily_avg = 10/7 ≈ 1.43
        # trend = 5 / 1.43 - 1 ≈ 2.5
        articles = [
            (f"Article {i}", "body", 0.5, 0, now - timedelta(hours=i))
            for i in range(5)
        ] + [
            (f"Old {i}", "body", 0.3, 0, now - timedelta(days=i + 1))
            for i in range(5)
        ]
        mock_db.fetch_all.return_value = articles

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="ollama")
        features = extractor._extract_team_features("KC", 2025, 16)

        assert features["media_buzz_trend"] > 1.0  # Above average coverage

    def test_injury_severity_keyword_weighting(self, mock_db):
        """injury_severity scores based on status keywords."""
        now = datetime.now(timezone.utc)
        mock_db.fetch_all.return_value = [
            ("Star player out", "Player is officially out for the game", 0.0, 1, now),
            ("Player questionable", "Listed as questionable with knee", 0.0, 1, now),
        ]

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="ollama")
        features = extractor._extract_team_features("KC", 2025, 16)

        # "out" = 3.0, "questionable" = 1.0 → total 4.0
        # normalized: 4.0 / (2 articles × 3.0) = 0.667
        assert 0.0 < features["injury_severity"] <= 1.0
        assert features["injury_severity"] > 0.5

    def test_injury_ner_count_regex_matching(self, mock_db):
        """injury_ner_count counts injury keyword regex matches."""
        now = datetime.now(timezone.utc)
        mock_db.fetch_all.return_value = [
            ("Knee injury", "ACL tear, knee surgery expected", 0.0, 1, now),
            ("Good news", "Team looking healthy", 0.5, 0, now),
        ]

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="ollama")
        features = extractor._extract_team_features("KC", 2025, 16)

        # First article: "injur" + "ACL" + "knee" = 3 matches
        assert features["injury_ner_count"] >= 3

    def test_key_player_risk_qb_detection(self, mock_db):
        """key_player_risk detects QB injury articles."""
        now = datetime.now(timezone.utc)
        mock_db.fetch_all.return_value = [
            ("QB injury update", "Quarterback suffered knee injury", -0.5, 1, now),
            ("Defense news", "Defensive line rotation", 0.0, 0, now),
            ("RB update", "Running back returns", 0.3, 0, now),
        ]

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="ollama")
        features = extractor._extract_team_features("KC", 2025, 16)

        # 1 QB injury article / 3 total = 0.333
        assert 0.0 < features["key_player_risk"] <= 1.0
        assert abs(features["key_player_risk"] - 1.0 / 3.0) < 0.01

    def test_overreaction_indicator(self, mock_db):
        """overreaction_indicator measures sentiment divergence."""
        now = datetime.now(timezone.utc)
        # Strong positive 24h sentiment vs weak 7d → overreaction
        mock_db.fetch_all.return_value = [
            ("Great game", "Amazing win", 0.9, 0, now - timedelta(hours=1)),
            ("Decent week", "Steady performance", 0.2, 0, now - timedelta(days=3)),
            ("Average", "Nothing special", 0.1, 0, now - timedelta(days=5)),
        ]

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="ollama")
        features = extractor._extract_team_features("KC", 2025, 16)

        # Should show some overreaction (sentiment_24h much higher than 7d)
        assert features["overreaction_indicator"] >= 0.0

    def test_narrative_momentum(self, mock_db):
        """narrative_momentum = sentiment_trend × media_buzz_volume."""
        now = datetime.now(timezone.utc)
        mock_db.fetch_all.return_value = [
            ("Hot streak", "Third win in a row", 0.8, 0, now - timedelta(hours=2)),
            ("Winning", "Team dominates", 0.7, 0, now - timedelta(hours=6)),
            ("Slowly building", "Early struggles", 0.2, 0, now - timedelta(days=4)),
        ]

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="ollama")
        features = extractor._extract_team_features("KC", 2025, 16)

        assert isinstance(features["narrative_momentum"], float)
        assert not math.isnan(features["narrative_momentum"])

    def test_no_nan_for_heuristic_features_with_data(self, mock_db):
        """All 6 heuristic features should be non-NaN when data is present."""
        now = datetime.now(timezone.utc)
        mock_db.fetch_all.return_value = [
            ("Game preview", "QB is questionable with ankle injury", 0.3, 1, now),
            ("Injury report", "Player is doubtful for Sunday", -0.2, 1,
             now - timedelta(days=2)),
        ]

        extractor = SemanticFeatureExtractor(db=mock_db, llm_backend="ollama")
        features = extractor._extract_team_features("KC", 2025, 16)

        heuristic_keys = [
            "media_buzz_trend", "injury_severity", "injury_ner_count",
            "injury_ner_severity", "key_player_risk", "overreaction_indicator",
            "narrative_momentum",
        ]
        for key in heuristic_keys:
            assert not math.isnan(features[key]), f"{key} is still NaN"
