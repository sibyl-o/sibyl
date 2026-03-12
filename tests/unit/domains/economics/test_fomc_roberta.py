"""Tests for FOMC RoBERTa Sentiment Analyzer."""

from __future__ import annotations

import pytest

from sibyl.domains.economics.fomc_roberta import (
    FOMCRoBERTaAnalyzer,
    RoBERTaSentiment,
)


class TestRoBERTaSentimentDataclass:
    """RoBERTaSentiment frozen dataclass."""

    def test_fields(self):
        s = RoBERTaSentiment(
            hawkish_score=0.6,
            dovish_score=0.3,
            net_sentiment=0.3,
            n_sentences=10,
            model_used="roberta",
        )
        assert s.hawkish_score == 0.6
        assert s.dovish_score == 0.3
        assert s.net_sentiment == 0.3
        assert s.n_sentences == 10
        assert s.model_used == "roberta"

    def test_frozen(self):
        s = RoBERTaSentiment(0.5, 0.5, 0.0, 5, "keyword")
        with pytest.raises(AttributeError):
            s.hawkish_score = 0.9  # type: ignore[misc]


class TestKeywordFallback:
    """Force keyword mode — no transformers needed."""

    def test_force_keyword_mode(self):
        analyzer = FOMCRoBERTaAnalyzer(force_keyword=True)
        result = analyzer.analyze(
            "The Committee decided to raise the target range for the "
            "federal funds rate. Inflation remains elevated above target. "
            "The labor market remains tight."
        )
        assert result.model_used == "keyword"
        assert isinstance(result.hawkish_score, float)
        assert isinstance(result.dovish_score, float)
        assert result.n_sentences > 0

    def test_keyword_hawkish_text(self):
        analyzer = FOMCRoBERTaAnalyzer(force_keyword=True)
        result = analyzer.analyze(
            "Inflation is running well above the two percent target. "
            "The Committee is strongly committed to tightening policy. "
            "Rate increases will continue until inflation moderates."
        )
        assert result.hawkish_score >= result.dovish_score

    def test_empty_text(self):
        analyzer = FOMCRoBERTaAnalyzer(force_keyword=True)
        result = analyzer.analyze("")
        assert result.n_sentences == 0
        assert result.hawkish_score == 0.0
        assert result.dovish_score == 0.0

    def test_whitespace_text(self):
        analyzer = FOMCRoBERTaAnalyzer(force_keyword=True)
        result = analyzer.analyze("   \n\t  ")
        assert result.n_sentences == 0


class TestGetFeatures:
    """Feature extraction interface."""

    def test_feature_keys(self):
        analyzer = FOMCRoBERTaAnalyzer(force_keyword=True)
        features = analyzer.get_features(
            "The Committee raised rates by 25 basis points. "
            "Inflation expectations remain well-anchored."
        )
        assert "fomc_roberta_hawkish" in features
        assert "fomc_roberta_dovish" in features
        assert "fomc_roberta_net" in features
        assert len(features) == 3

    def test_net_equals_hawk_minus_dove(self):
        analyzer = FOMCRoBERTaAnalyzer(force_keyword=True)
        features = analyzer.get_features("The labor market is strong. Price pressures persist.")
        assert features["fomc_roberta_net"] == pytest.approx(
            features["fomc_roberta_hawkish"] - features["fomc_roberta_dovish"],
            abs=1e-9,
        )
