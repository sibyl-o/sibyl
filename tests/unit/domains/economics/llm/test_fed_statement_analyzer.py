"""Tests for Claude-powered FOMC statement analyzer."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.economics.llm.fed_statement_analyzer import (
    FedAnalyzerConfig,
    FedStatementAnalyzer,
    FedStatementSignals,
    _DOVISH_TERMS,
    _HAWKISH_TERMS,
)


class TestFedStatementSignals:
    def test_defaults(self):
        s = FedStatementSignals()
        assert s.hawkish_score == 0.0
        assert s.confidence == 0.0
        assert s.dissent_count == 0
        assert s.used_llm is False

    def test_features(self):
        s = FedStatementSignals(
            hawkish_score=0.3,
            confidence=0.8,
            dissent_count=1,
            data_dependent=0.6,
            stance_shift=-0.2,
            risk_tilt=-0.1,
        )
        f = s.features()
        assert f["fed_hawkish_score"] == 0.3
        assert f["fed_confidence"] == 0.8
        assert f["fed_dissent_count"] == 1.0
        assert f["fed_data_dependent"] == 0.6
        assert f["fed_stance_shift"] == -0.2
        assert f["fed_risk_tilt"] == -0.1
        assert len(f) == 6


class TestFedAnalyzerConfig:
    def test_defaults(self):
        cfg = FedAnalyzerConfig()
        assert cfg.api_key == ""
        assert cfg.enabled is True
        assert cfg.temperature == 0.0

    def test_custom(self):
        cfg = FedAnalyzerConfig(api_key="sk-test", model="claude-sonnet-4-6")
        assert cfg.api_key == "sk-test"
        assert cfg.model == "claude-sonnet-4-6"


class TestKeywordSets:
    def test_hawkish_terms_not_empty(self):
        assert len(_HAWKISH_TERMS) > 5

    def test_dovish_terms_not_empty(self):
        assert len(_DOVISH_TERMS) > 5

    def test_no_overlap(self):
        assert len(_HAWKISH_TERMS & _DOVISH_TERMS) == 0


class TestKeywordFallback:
    @pytest.fixture
    def analyzer(self):
        # No API key → keyword mode only
        return FedStatementAnalyzer(FedAnalyzerConfig(enabled=False))

    def test_empty_text(self, analyzer):
        s = analyzer.analyze("")
        assert s.hawkish_score == 0.0
        assert s.confidence == 0.0

    def test_hawkish_text(self, analyzer):
        text = (
            "Inflation remains elevated. Price pressures are strong. "
            "The committee sees upside risks to inflation. "
            "The labor market remains robust with strong demand."
        )
        s = analyzer.analyze(text)
        assert s.hawkish_score > 0
        assert s.used_llm is False

    def test_dovish_text(self, analyzer):
        text = (
            "The economy shows signs of slowdown and cooling. "
            "Disinflation is making progress on inflation. "
            "There are significant downside risks to the outlook. "
            "It may be appropriate to reduce the policy rate."
        )
        s = analyzer.analyze(text)
        assert s.hawkish_score < 0
        assert s.used_llm is False

    def test_balanced_text(self, analyzer):
        text = "Inflation is elevated but the economy is showing signs of cooling."
        s = analyzer.analyze(text)
        # Mixed signal → near zero
        assert abs(s.hawkish_score) <= 1.0

    def test_data_dependent_detection(self, analyzer):
        text = "The committee will be data dependent and will monitor incoming data carefully."
        s = analyzer.analyze(text)
        assert s.data_dependent > 0

    def test_dissent_detection(self, analyzer):
        text = "Governor X voted against the action, dissenting from the majority."
        s = analyzer.analyze(text)
        assert s.dissent_count >= 1

    def test_risk_tilt_upside(self, analyzer):
        text = "The committee sees upside risk to inflation and stronger than expected growth."
        s = analyzer.analyze(text)
        assert s.risk_tilt > 0

    def test_risk_tilt_downside(self, analyzer):
        text = "There are downside risk to growth and weaker than expected demand."
        s = analyzer.analyze(text)
        assert s.risk_tilt < 0

    def test_stance_shift_with_previous(self, analyzer):
        text = (
            "Inflation remains elevated. Price pressures persist. "
            "The committee sees tightening as appropriate."
        )
        s = analyzer.analyze(text, previous_score=-0.5)
        # Hawkish text after dovish previous → positive stance_shift
        assert s.stance_shift > 0

    def test_confidence_caps_at_half(self, analyzer):
        # Keyword confidence maxes at 0.5
        text = " ".join(list(_HAWKISH_TERMS)[:10])
        s = analyzer.analyze(text)
        assert s.confidence <= 0.5

    def test_whitespace_only_text(self, analyzer):
        s = analyzer.analyze("   \n\t  ")
        assert s.hawkish_score == 0.0


class TestLLMAnalysis:
    def test_llm_response_parsed(self):
        """Test that a mocked Claude response is correctly parsed."""
        mock_response = MagicMock()
        mock_block = MagicMock()
        mock_block.text = json.dumps(
            {
                "hawkish_score": 0.4,
                "confidence": 0.85,
                "dissent_count": 1,
                "data_dependent": 0.3,
                "stance_shift": 0.1,
                "risk_tilt": 0.2,
                "key_phrases": ["elevated inflation", "strong labor market"],
            }
        )
        mock_response.content = [mock_block]

        mock_client = MagicMock()
        mock_client.messages.create.return_value = mock_response

        analyzer = FedStatementAnalyzer(FedAnalyzerConfig(api_key="sk-test"))
        analyzer._use_llm = True
        analyzer._client = mock_client

        s = analyzer.analyze("The committee decided...")
        assert s.hawkish_score == 0.4
        assert s.confidence == 0.85
        assert s.dissent_count == 1
        assert s.used_llm is True
        assert len(s.key_phrases) == 2

    def test_llm_falls_back_on_error(self):
        """If Claude call fails, should fall back to keywords."""
        mock_client = MagicMock()
        mock_client.messages.create.side_effect = RuntimeError("API error")

        analyzer = FedStatementAnalyzer(FedAnalyzerConfig(api_key="sk-test"))
        analyzer._use_llm = True
        analyzer._client = mock_client

        s = analyzer.analyze("Inflation remains elevated with price pressures.")
        assert s.used_llm is False  # Fell back to keywords
        assert s.hawkish_score > 0  # Keywords detected hawkish

    def test_llm_clamping(self):
        """Values outside bounds should be clamped."""
        mock_response = MagicMock()
        mock_block = MagicMock()
        mock_block.text = json.dumps(
            {
                "hawkish_score": 5.0,  # Should clamp to 1.0
                "confidence": -0.5,  # Should clamp to 0.0
                "dissent_count": 100,  # Should clamp to 10
                "data_dependent": 2.0,  # Should clamp to 1.0
                "stance_shift": -5.0,  # Should clamp to -1.0
                "risk_tilt": 3.0,  # Should clamp to 1.0
            }
        )
        mock_response.content = [mock_block]

        mock_client = MagicMock()
        mock_client.messages.create.return_value = mock_response

        analyzer = FedStatementAnalyzer(FedAnalyzerConfig(api_key="sk-test"))
        analyzer._use_llm = True
        analyzer._client = mock_client

        s = analyzer.analyze("Some text")
        assert s.hawkish_score == 1.0
        assert s.confidence == 0.0
        assert s.dissent_count == 10
        assert s.data_dependent == 1.0
        assert s.stance_shift == -1.0
        assert s.risk_tilt == 1.0

    def test_estimated_cost(self):
        analyzer = FedStatementAnalyzer()
        assert analyzer.estimated_cost_usd > 0
        assert analyzer.estimated_cost_usd < 1.0
