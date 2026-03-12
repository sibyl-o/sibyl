"""Tests for LLM signal layer (news analyzer, narrative regime, signal cache)."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.crypto.llm_signals.narrative_regime import (
    NarrativeRegime,
    NarrativeRegimeDetector,
)
from sibyl.domains.crypto.llm_signals.news_analyzer import (
    ClaudeNewsAnalyzer,
    EVENT_TYPES,
    NewsAnalysis,
    NewsAnalyzerConfig,
    StructuredEvent,
)
from sibyl.domains.crypto.llm_signals.signal_cache import (
    LLMSignalCache,
    LLMSignalCacheConfig,
    LLMSignalSnapshot,
)


# =========================================================================
# LLMSignalSnapshot
# =========================================================================


class TestLLMSignalSnapshot:
    def test_default_is_neutral(self) -> None:
        snap = LLMSignalSnapshot()
        assert snap.is_default
        assert snap.news_sentiment == 0.0
        assert snap.news_confidence == 0.0
        assert snap.event_count == 0

    def test_non_default(self) -> None:
        snap = LLMSignalSnapshot(news_sentiment=0.5, news_confidence=0.8, event_count=2)
        assert not snap.is_default

    def test_event_fields_default_zero(self) -> None:
        snap = LLMSignalSnapshot()
        assert snap.event_severity == 0.0
        assert snap.event_type_encoded == 0
        assert snap.event_recency_hours == 0.0

    def test_social_fields_default_zero(self) -> None:
        snap = LLMSignalSnapshot()
        assert snap.social_sentiment == 0.0
        assert snap.social_momentum == 0.0

    def test_snapshot_with_events(self) -> None:
        snap = LLMSignalSnapshot(
            news_sentiment=0.5,
            news_confidence=0.8,
            event_count=2,
            event_severity=0.7,
            event_type_encoded=3,
            event_recency_hours=1.5,
            social_sentiment=0.4,
            social_momentum=0.1,
        )
        assert snap.event_severity == 0.7
        assert snap.event_type_encoded == 3
        assert snap.social_sentiment == 0.4
        assert not snap.is_default

    def test_frozen(self) -> None:
        snap = LLMSignalSnapshot()
        with pytest.raises(AttributeError):
            snap.news_sentiment = 1.0  # type: ignore[misc]


# =========================================================================
# LLMSignalCache
# =========================================================================


class TestLLMSignalCache:
    def test_empty_cache_returns_default(self) -> None:
        cache = LLMSignalCache()
        snap = cache.get("BTC")
        assert snap.is_default

    def test_set_and_get(self) -> None:
        cache = LLMSignalCache()
        snap = LLMSignalSnapshot(news_sentiment=0.5, event_count=1)
        cache.set("BTC", snap)
        result = cache.get("BTC")
        assert result.news_sentiment == 0.5
        assert result.event_count == 1

    def test_ttl_expiry(self) -> None:
        cfg = LLMSignalCacheConfig(ttl_seconds=0.1)
        cache = LLMSignalCache(config=cfg)
        cache.set("BTC", LLMSignalSnapshot(news_sentiment=0.5))
        assert cache.get("BTC").news_sentiment == 0.5
        time.sleep(0.15)
        assert cache.get("BTC").is_default

    def test_different_assets_independent(self) -> None:
        cache = LLMSignalCache()
        cache.set("BTC", LLMSignalSnapshot(news_sentiment=0.5))
        cache.set("ETH", LLMSignalSnapshot(news_sentiment=-0.3))
        assert cache.get("BTC").news_sentiment == 0.5
        assert cache.get("ETH").news_sentiment == -0.3

    def test_cost_tracking(self) -> None:
        cfg = LLMSignalCacheConfig(max_daily_cost_usd=0.10)
        cache = LLMSignalCache(config=cfg)
        assert cache.record_cost(0.05)  # OK
        assert cache.record_cost(0.04)  # OK
        assert not cache.record_cost(0.02)  # Over limit
        assert cache.daily_cost_usd == pytest.approx(0.11, abs=1e-6)

    def test_background_refresh(self) -> None:
        call_count = {"n": 0}

        def mock_refresh(asset: str) -> LLMSignalSnapshot:
            call_count["n"] += 1
            return LLMSignalSnapshot(news_sentiment=0.1 * call_count["n"])

        cfg = LLMSignalCacheConfig(
            refresh_interval_seconds=0.1,
            assets=["BTC"],
            ttl_seconds=10.0,
        )
        cache = LLMSignalCache(config=cfg, refresh_fn=mock_refresh)

        cache.start_background_refresh()
        assert cache.is_running
        time.sleep(0.35)
        cache.stop_background_refresh()

        assert not cache.is_running
        assert call_count["n"] >= 2  # should have refreshed at least twice
        snap = cache.get("BTC")
        assert snap.news_sentiment > 0.0  # was populated by refresh

    def test_no_refresh_when_disabled(self) -> None:
        cfg = LLMSignalCacheConfig(enabled=False)
        cache = LLMSignalCache(config=cfg, refresh_fn=lambda a: LLMSignalSnapshot())
        cache.start_background_refresh()
        assert not cache.is_running

    def test_refresh_failure_doesnt_crash(self) -> None:
        def failing_refresh(asset: str) -> LLMSignalSnapshot:
            raise RuntimeError("API down")

        cfg = LLMSignalCacheConfig(
            refresh_interval_seconds=0.05,
            assets=["BTC"],
        )
        cache = LLMSignalCache(config=cfg, refresh_fn=failing_refresh)
        cache.start_background_refresh()
        time.sleep(0.15)
        cache.stop_background_refresh()
        # Should not crash, cache returns defaults
        assert cache.get("BTC").is_default

    def test_thread_safety(self) -> None:
        cache = LLMSignalCache()
        errors = []

        def writer() -> None:
            try:
                for i in range(100):
                    cache.set("BTC", LLMSignalSnapshot(news_sentiment=i * 0.01))
            except Exception as e:
                errors.append(e)

        def reader() -> None:
            try:
                for _ in range(100):
                    cache.get("BTC")
            except Exception as e:
                errors.append(e)

        threads = [
            threading.Thread(target=writer),
            threading.Thread(target=reader),
            threading.Thread(target=writer),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors


# =========================================================================
# NewsAnalysis
# =========================================================================


class TestNewsAnalysis:
    def test_default(self) -> None:
        a = NewsAnalysis()
        assert a.is_default
        assert a.n_headlines == 0

    def test_non_default(self) -> None:
        a = NewsAnalysis(n_headlines=5, sentiment_score=0.5, confidence=0.8)
        assert not a.is_default


# =========================================================================
# ClaudeNewsAnalyzer
# =========================================================================


class TestClaudeNewsAnalyzer:
    def test_empty_headlines(self) -> None:
        analyzer = ClaudeNewsAnalyzer()
        result = analyzer.analyze([])
        assert result.is_default

    def test_keyword_fallback_bullish(self) -> None:
        analyzer = ClaudeNewsAnalyzer()  # no API key → keyword mode
        headlines = [
            "Bitcoin ETF sees massive surge in institutional adoption",
            "BTC rally continues as price hits new record",
        ]
        result = analyzer.analyze(headlines, "BTC")
        assert result.sentiment_score > 0
        assert not result.used_llm
        assert result.n_headlines == 2

    def test_keyword_fallback_bearish(self) -> None:
        analyzer = ClaudeNewsAnalyzer()
        headlines = [
            "SEC launches investigation into major crypto exchange",
            "Bitcoin crashes amid regulatory crackdown fears",
        ]
        result = analyzer.analyze(headlines, "BTC")
        assert result.sentiment_score < 0

    def test_keyword_fallback_neutral(self) -> None:
        analyzer = ClaudeNewsAnalyzer()
        headlines = [
            "Bitcoin price unchanged today",
            "Markets await next move",
        ]
        result = analyzer.analyze(headlines, "BTC")
        assert abs(result.sentiment_score) < 0.01
        assert result.confidence < 0.2

    def test_max_headlines_trimmed(self) -> None:
        cfg = NewsAnalyzerConfig(max_headlines=3)
        analyzer = ClaudeNewsAnalyzer(config=cfg)
        headlines = [f"Headline {i}" for i in range(10)]
        result = analyzer.analyze(headlines)
        # Should only process first 3 headlines
        # (keyword scoring is so weak on generic headlines it returns neutral)
        assert result.n_headlines == 3  # trimmed

    def test_estimated_cost(self) -> None:
        analyzer = ClaudeNewsAnalyzer()
        assert analyzer.estimated_cost_usd > 0

    def test_llm_mode_requires_api_key(self) -> None:
        cfg = NewsAnalyzerConfig(api_key="", enabled=True)
        analyzer = ClaudeNewsAnalyzer(config=cfg)
        assert not analyzer._use_llm

    def test_llm_fallback_on_error(self) -> None:
        cfg = NewsAnalyzerConfig(api_key="test-key")
        analyzer = ClaudeNewsAnalyzer(config=cfg)
        # Manually set up LLM mode with a mock client
        analyzer._client = MagicMock()
        analyzer._client.messages.create.side_effect = RuntimeError("API error")
        analyzer._use_llm = True

        result = analyzer.analyze(["Bitcoin surge rally breakout"], "BTC")
        # Falls back to keywords, doesn't crash
        assert not result.used_llm
        assert result.sentiment_score > 0

    def test_llm_success(self) -> None:
        cfg = NewsAnalyzerConfig(api_key="test-key")
        analyzer = ClaudeNewsAnalyzer(config=cfg)

        mock_response = MagicMock()
        mock_response.content = [MagicMock()]
        mock_response.content[
            0
        ].text = (
            '{"sentiment_score": 0.7, "confidence": 0.9, "key_events": ["ETF approval expected"]}'
        )

        analyzer._client = MagicMock()
        analyzer._client.messages.create.return_value = mock_response
        analyzer._use_llm = True

        result = analyzer.analyze(["Bitcoin ETF approval expected"], "BTC")
        assert result.used_llm
        assert result.sentiment_score == pytest.approx(0.7)
        assert result.confidence == pytest.approx(0.9)
        assert len(result.key_events) == 1

    def test_llm_clamping(self) -> None:
        cfg = NewsAnalyzerConfig(api_key="test-key")
        analyzer = ClaudeNewsAnalyzer(config=cfg)

        mock_response = MagicMock()
        mock_response.content = [MagicMock()]
        mock_response.content[
            0
        ].text = '{"sentiment_score": 5.0, "confidence": 2.0, "key_events": []}'

        analyzer._client = MagicMock()
        analyzer._client.messages.create.return_value = mock_response
        analyzer._use_llm = True

        result = analyzer.analyze(["test"], "BTC")
        assert result.sentiment_score == 1.0  # clamped
        assert result.confidence == 1.0  # clamped


# =========================================================================
# StructuredEvent & Extended Analyzer
# =========================================================================


class TestStructuredEvent:
    def test_create(self) -> None:
        e = StructuredEvent(
            event_type="regulatory_action",
            magnitude=0.7,
            affected_assets=["ETH"],
            description="SEC lawsuit",
        )
        assert e.event_type == "regulatory_action"
        assert e.magnitude == 0.7

    def test_invalid_type_clamped(self) -> None:
        e = StructuredEvent(event_type="unknown", magnitude=1.5, affected_assets=[], description="")
        assert e.magnitude == 1.5  # clamped in analyzer, not in dataclass

    def test_event_types_enum(self) -> None:
        assert "hack" in EVENT_TYPES
        assert "regulatory_action" in EVENT_TYPES
        assert "listing" in EVENT_TYPES
        assert len(EVENT_TYPES) == 8


class TestNewsAnalyzerExtended:
    def test_keyword_fallback_produces_structured_events(self) -> None:
        analyzer = ClaudeNewsAnalyzer(NewsAnalyzerConfig(enabled=False))
        result = analyzer.analyze(
            ["SEC files lawsuit against major exchange", "Bitcoin ETF approved by regulators"],
            asset="BTC",
        )
        assert isinstance(result.structured_events, list)

    def test_analyze_with_social_context(self) -> None:
        analyzer = ClaudeNewsAnalyzer(NewsAnalyzerConfig(enabled=False))
        result = analyzer.analyze(
            ["Bitcoin rallies to new high"],
            asset="BTC",
            social_context="Reddit: 500 posts, sentiment bullish",
        )
        assert result.social_sentiment is not None

    def test_keyword_social_context_sentiment(self) -> None:
        analyzer = ClaudeNewsAnalyzer(NewsAnalyzerConfig(enabled=False))
        result = analyzer.analyze(
            [],
            asset="BTC",
            social_context="Reddit: surge rally etf moon bullish",
        )
        # With bullish social keywords, sentiment should be positive
        assert result.social_sentiment is not None
        assert result.social_sentiment >= 0.0


# =========================================================================
# Extractor LLM Features
# =========================================================================


class TestExtractorLLMFeatures:
    def test_new_event_features_present(self) -> None:
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor.__new__(CryptoFeatureExtractor)
        empty = ext._empty_features()
        assert "llm_event_severity" in empty
        assert "llm_event_type_encoded" in empty
        assert "llm_event_recency_hours" in empty
        assert "llm_social_sentiment" in empty
        assert "llm_social_momentum" in empty

    def test_llm_features_from_snapshot(self) -> None:
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor.__new__(CryptoFeatureExtractor)
        snap = LLMSignalSnapshot(
            news_sentiment=0.5,
            news_confidence=0.8,
            event_count=2,
            event_severity=0.7,
            event_type_encoded=3,
            event_recency_hours=1.5,
            social_sentiment=0.4,
            social_momentum=0.1,
        )
        features = ext._llm_signal_features(snap)
        assert features["llm_event_severity"] == 0.7
        assert features["llm_event_type_encoded"] == 3.0
        assert features["llm_event_recency_hours"] == 1.5
        assert features["llm_social_sentiment"] == 0.4
        assert features["llm_social_momentum"] == 0.1

    def test_llm_features_none_returns_nan(self) -> None:
        import math
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor.__new__(CryptoFeatureExtractor)
        features = ext._llm_signal_features(None)
        assert math.isnan(features["llm_event_severity"])
        assert math.isnan(features["llm_social_sentiment"])


# =========================================================================
# NarrativeRegime
# =========================================================================


class TestNarrativeRegime:
    def test_default(self) -> None:
        r = NarrativeRegime()
        assert r.is_default
        assert r.dominant == "neutral"

    def test_non_default(self) -> None:
        r = NarrativeRegime(risk_on=0.8, dominant="risk_on")
        assert not r.is_default


# =========================================================================
# NarrativeRegimeDetector
# =========================================================================


class TestNarrativeRegimeDetector:
    def test_default_analysis_returns_neutral(self) -> None:
        detector = NarrativeRegimeDetector()
        result = detector.classify(NewsAnalysis())
        assert result.neutral == 1.0
        assert result.dominant == "neutral"

    def test_bullish_sentiment_returns_risk_on(self) -> None:
        detector = NarrativeRegimeDetector()
        analysis = NewsAnalysis(
            sentiment_score=0.7,
            confidence=0.9,
            key_events=["ETF approval announcement"],
            n_headlines=5,
        )
        result = detector.classify(analysis)
        assert result.risk_on > result.risk_off
        assert result.dominant == "risk_on"

    def test_bearish_sentiment_returns_risk_off(self) -> None:
        detector = NarrativeRegimeDetector()
        analysis = NewsAnalysis(
            sentiment_score=-0.8,
            confidence=0.9,
            key_events=["Major crash liquidation event"],
            n_headlines=5,
        )
        result = detector.classify(analysis)
        assert result.risk_off > result.risk_on
        assert result.dominant == "risk_off"

    def test_regulatory_keywords_boost(self) -> None:
        detector = NarrativeRegimeDetector()
        analysis = NewsAnalysis(
            sentiment_score=-0.3,
            confidence=0.6,
            key_events=["SEC launches enforcement action against exchange"],
            n_headlines=3,
        )
        result = detector.classify(analysis)
        assert result.regulatory_fear > 0.0
        assert result.dominant == "regulatory_fear"

    def test_weak_sentiment_stays_neutral(self) -> None:
        detector = NarrativeRegimeDetector()
        analysis = NewsAnalysis(
            sentiment_score=0.1,
            confidence=0.3,
            key_events=[],
            n_headlines=5,
        )
        result = detector.classify(analysis)
        assert result.dominant == "neutral"

    def test_regime_scores_sum_to_one(self) -> None:
        detector = NarrativeRegimeDetector()
        analysis = NewsAnalysis(
            sentiment_score=0.5,
            confidence=0.7,
            key_events=["SEC investigation", "Market rally continues"],
            n_headlines=10,
        )
        result = detector.classify(analysis)
        total = result.risk_on + result.risk_off + result.regulatory_fear + result.neutral
        assert abs(total - 1.0) < 0.01

    def test_multiple_events(self) -> None:
        detector = NarrativeRegimeDetector()
        analysis = NewsAnalysis(
            sentiment_score=-0.5,
            confidence=0.8,
            key_events=[
                "SEC crackdown on DeFi protocols",
                "Exchange collapse leads to insolvency",
                "New regulatory framework proposed",
            ],
            n_headlines=15,
        )
        result = detector.classify(analysis)
        assert result.regulatory_fear > 0
        assert result.risk_off > 0
