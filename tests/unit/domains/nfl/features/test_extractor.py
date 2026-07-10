"""Tests for the NFL feature orchestrator."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor


@pytest.fixture
def mock_db():
    return MagicMock()


@pytest.fixture
def extractor(mock_db):
    return NFLFeatureExtractor(mock_db)


class TestInit:
    def test_creates_all_sub_extractors(self, extractor):
        assert extractor._play is not None
        assert extractor._tracking is not None
        assert extractor._qbr is not None
        assert extractor._opponent is not None
        assert extractor._situational is not None
        assert extractor._market is not None
        assert extractor._synthetic is not None
        assert extractor._semantic is not None

    def test_shares_db_instance(self, mock_db, extractor):
        assert extractor._play.db is mock_db
        assert extractor._tracking.db is mock_db
        assert extractor._qbr.db is mock_db


class TestExtract:
    def test_returns_dict(self, extractor):
        with patch.object(extractor, "_extract_all", return_value={"feat_1": 0.5}):
            result = extractor.extract("KC", "BAL", 2025, 5)
            assert isinstance(result, dict)

    def test_calls_extract_all(self, extractor):
        with patch.object(extractor, "_extract_all", return_value={"feat_1": 0.5}) as mock:
            extractor.extract("KC", "BAL", 2025, 5)
            mock.assert_called_once_with("KC", "BAL", 2025, 5)

    def test_graceful_degradation_on_failure(self, extractor):
        with patch.object(extractor, "_extract_all", side_effect=Exception("DB down")):
            result = extractor.extract("KC", "BAL", 2025, 5)
            assert isinstance(result, dict)
            # Should return defaults, all float values
            for v in result.values():
                assert isinstance(v, (int, float))


class TestCaching:
    def test_cache_hit(self, extractor):
        with patch.object(extractor, "_extract_all", return_value={"feat_1": 0.5}) as mock:
            extractor.extract("KC", "BAL", 2025, 5)
            extractor.extract("KC", "BAL", 2025, 5)
            assert mock.call_count == 1

    def test_cache_miss_different_params(self, extractor):
        with patch.object(extractor, "_extract_all", return_value={"feat_1": 0.5}) as mock:
            extractor.extract("KC", "BAL", 2025, 5)
            extractor.extract("KC", "BAL", 2025, 6)
            assert mock.call_count == 2

    def test_cache_miss_different_teams(self, extractor):
        with patch.object(extractor, "_extract_all", return_value={"feat_1": 0.5}) as mock:
            extractor.extract("KC", "BAL", 2025, 5)
            extractor.extract("SF", "SEA", 2025, 5)
            assert mock.call_count == 2

    def test_cache_expiry(self, extractor):
        extractor.CACHE_TTL = 0.01  # 10ms TTL for testing
        with patch.object(extractor, "_extract_all", return_value={"feat_1": 0.5}) as mock:
            extractor.extract("KC", "BAL", 2025, 5)
            time.sleep(0.02)
            extractor.extract("KC", "BAL", 2025, 5)
            assert mock.call_count == 2

    def test_clear_cache(self, extractor):
        with patch.object(extractor, "_extract_all", return_value={"feat_1": 0.5}) as mock:
            extractor.extract("KC", "BAL", 2025, 5)
            extractor.clear_cache()
            extractor.extract("KC", "BAL", 2025, 5)
            assert mock.call_count == 2


class TestExtractAll:
    """Test the full extraction pipeline with mocked sub-extractors."""

    def test_merges_team_level_with_prefixes(self, extractor):
        # Mock play features returning team-level data
        extractor._play.extract_offensive = MagicMock(return_value={"off_epa": 0.1})
        extractor._play.extract_defensive = MagicMock(return_value={"def_epa": -0.05})
        extractor._play.extract_possession_value = MagicMock(return_value={"poss_val": 3.2})
        extractor._play.extract_playcalling = MagicMock(return_value={"pass_rate": 0.55})
        extractor._play.extract_turnover_luck = MagicMock(return_value={"to_luck": 0.02})
        extractor._tracking.extract = MagicMock(return_value={"ngs_cpoe": 0.03})
        extractor._qbr.extract = MagicMock(return_value={"qbr_total": 65.0})
        extractor._opponent.extract = MagicMock(return_value={"opp_adj_epa": 0.08})
        extractor._situational.extract = MagicMock(return_value={"is_primetime": 1.0})
        extractor._market.extract = MagicMock(return_value={"opening_consensus": -2.5})
        extractor._synthetic.extract = MagicMock(return_value={"syn_qb_ol": 0.15})
        extractor._semantic.extract = MagicMock(return_value={"sem_sentiment": 0.6})

        result = extractor._extract_all("KC", "BAL", 2025, 5)

        # Home team features should be prefixed
        assert "home_off_epa" in result
        assert "home_def_epa" in result
        assert "home_ngs_cpoe" in result
        assert "home_qbr_total" in result

        # Away team features should be prefixed
        assert "away_off_epa" in result
        assert "away_def_epa" in result
        assert "away_ngs_cpoe" in result
        assert "away_qbr_total" in result

        # Matchup-level features (no prefix)
        assert "to_luck" in result
        assert "opp_adj_epa" in result
        assert "is_primetime" in result
        assert "opening_consensus" in result
        assert "sem_sentiment" in result

        # Synthetic (derived, no prefix)
        assert "syn_qb_ol" in result

    def test_team_level_called_twice(self, extractor):
        extractor._play.extract_offensive = MagicMock(return_value={})
        extractor._play.extract_defensive = MagicMock(return_value={})
        extractor._play.extract_possession_value = MagicMock(return_value={})
        extractor._play.extract_playcalling = MagicMock(return_value={})
        extractor._play.extract_turnover_luck = MagicMock(return_value={})
        extractor._tracking.extract = MagicMock(return_value={})
        extractor._qbr.extract = MagicMock(return_value={})
        extractor._opponent.extract = MagicMock(return_value={})
        extractor._situational.extract = MagicMock(return_value={})
        extractor._market.extract = MagicMock(return_value={})
        extractor._synthetic.extract = MagicMock(return_value={})
        extractor._semantic.extract = MagicMock(return_value={})

        extractor._extract_all("KC", "BAL", 2025, 5)

        # Team-level extractors called with home then away
        assert extractor._play.extract_offensive.call_count == 2
        assert extractor._play.extract_defensive.call_count == 2
        assert extractor._tracking.extract.call_count == 2
        assert extractor._qbr.extract.call_count == 2

        # Matchup-level called once
        assert extractor._opponent.extract.call_count == 1
        assert extractor._situational.extract.call_count == 1
        assert extractor._market.extract.call_count == 1
        assert extractor._semantic.extract.call_count == 1

    def test_sub_extractor_failure_isolated(self, extractor):
        """One sub-extractor failing shouldn't break others."""
        extractor._play.extract_offensive = MagicMock(return_value={"off_epa": 0.1})
        extractor._play.extract_defensive = MagicMock(return_value={"def_epa": -0.05})
        extractor._play.extract_possession_value = MagicMock(return_value={"poss_val": 3.2})
        extractor._play.extract_playcalling = MagicMock(return_value={"pass_rate": 0.55})
        extractor._play.extract_turnover_luck = MagicMock(return_value={"to_luck": 0.02})
        extractor._tracking.extract = MagicMock(side_effect=Exception("NGS table missing"))
        extractor._qbr.extract = MagicMock(return_value={"qbr_total": 65.0})
        extractor._opponent.extract = MagicMock(return_value={"opp_adj_epa": 0.08})
        extractor._situational.extract = MagicMock(return_value={"is_primetime": 1.0})
        extractor._market.extract = MagicMock(return_value={"opening_consensus": -2.5})
        extractor._synthetic.extract = MagicMock(return_value={"syn_qb_ol": 0.15})
        extractor._semantic.extract = MagicMock(return_value={"sem_sentiment": 0.6})

        result = extractor._extract_all("KC", "BAL", 2025, 5)

        # Play features should still be present
        assert "home_off_epa" in result
        # Tracking failed — should not have tracking features
        assert "home_ngs_cpoe" not in result
        # QBR should still be present
        assert "home_qbr_total" in result

    def test_synthetic_receives_base_features(self, extractor):
        extractor._play.extract_offensive = MagicMock(return_value={"off_epa": 0.1})
        extractor._play.extract_defensive = MagicMock(return_value={})
        extractor._play.extract_possession_value = MagicMock(return_value={})
        extractor._play.extract_playcalling = MagicMock(return_value={})
        extractor._play.extract_turnover_luck = MagicMock(return_value={})
        extractor._tracking.extract = MagicMock(return_value={})
        extractor._qbr.extract = MagicMock(return_value={})
        extractor._opponent.extract = MagicMock(return_value={})
        extractor._situational.extract = MagicMock(return_value={})
        extractor._market.extract = MagicMock(return_value={})
        extractor._synthetic.extract = MagicMock(return_value={"syn_feat": 0.5})
        extractor._semantic.extract = MagicMock(return_value={})

        extractor._extract_all("KC", "BAL", 2025, 5)

        # Synthetic should receive accumulated base features
        call_args = extractor._synthetic.extract.call_args[0][0]
        assert isinstance(call_args, dict)
        assert "home_off_epa" in call_args
