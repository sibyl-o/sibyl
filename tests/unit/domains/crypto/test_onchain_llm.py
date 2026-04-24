"""Tests for OnChainLLMAnalyzer — LLM interpretation of on-chain metrics."""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

import pytest

from sibyl.domains.crypto.onchain_llm import (
    OnChainLLMAnalyzer,
    OnChainLLMConfig,
    OnChainSignal,
)

# =========================================================================
# Helpers
# =========================================================================


def _mock_anthropic_response(data: dict) -> MagicMock:
    """Create a mock Anthropic message response with JSON content."""
    mock_msg = MagicMock()
    mock_block = MagicMock()
    mock_block.text = json.dumps(data)
    mock_msg.content = [mock_block]
    return mock_msg


def _patch_anthropic(monkeypatch: pytest.MonkeyPatch, data: dict) -> None:
    """Patch the Claude client factory to return a fixed response.

    2026-04-23: onchain_llm now imports from sibyl.claude_cli. Patch the
    factory + its Anthropic alias so tests see a mocked `messages.create`.
    """
    mock_client = MagicMock()
    mock_client.messages.create.return_value = _mock_anthropic_response(data)

    def fake_factory(*args, **kwargs):
        return mock_client

    monkeypatch.setattr("sibyl.claude_cli.Anthropic", fake_factory)
    # onchain_llm does `from sibyl import claude_cli as anthropic` inside a
    # function, so re-import path is via sibyl.claude_cli.Anthropic —
    # already patched above.


# =========================================================================
# OnChainLLMConfig
# =========================================================================


class TestOnChainLLMConfig:
    def test_defaults(self) -> None:
        cfg = OnChainLLMConfig()
        assert cfg.llm_model == "claude-haiku-4-5-20251001"
        assert cfg.cache_ttl_seconds == 3600.0
        assert cfg.max_retries == 2


# =========================================================================
# OnChainSignal
# =========================================================================


class TestOnChainSignal:
    def test_defaults(self) -> None:
        sig = OnChainSignal()
        assert sig.sentiment == 0.0
        assert sig.confidence == 0.0
        assert sig.classification == "neutral"
        assert sig.reasoning == ""
        assert sig.cached is False

    def test_custom_values(self) -> None:
        sig = OnChainSignal(
            sentiment=0.7,
            confidence=0.9,
            classification="accumulation",
            reasoning="Strong buying",
        )
        assert sig.sentiment == 0.7
        assert sig.classification == "accumulation"


# =========================================================================
# Cache behavior
# =========================================================================


class TestCache:
    def test_cache_hit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Same call returns cached=True on second invocation."""
        analyzer = OnChainLLMAnalyzer()

        response_data = {
            "sentiment": 0.5,
            "confidence": 0.8,
            "classification": "accumulation",
            "reasoning": "Whales buying",
        }
        _patch_anthropic(monkeypatch, response_data)

        metrics = {"large_tx_count": 100, "whale_balance_change": 500}

        # First call
        r1 = analyzer.analyze_whale_movements(metrics)
        assert r1.sentiment == 0.5
        assert r1.cached is False

        # Second call — should hit cache
        r2 = analyzer.analyze_whale_movements(metrics)
        assert r2.cached is True
        assert r2.sentiment == 0.5

    def test_cache_expired(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """After TTL expires, new call is made."""
        config = OnChainLLMConfig(cache_ttl_seconds=10.0)
        analyzer = OnChainLLMAnalyzer(config)

        t = [100.0]
        monkeypatch.setattr(time, "monotonic", lambda: t[0])

        response_data = {
            "sentiment": 0.3,
            "confidence": 0.6,
            "classification": "neutral",
            "reasoning": "Mixed signals",
        }
        _patch_anthropic(monkeypatch, response_data)

        metrics = {"large_tx_count": 50}

        # First call at t=100
        r1 = analyzer.analyze_whale_movements(metrics)
        assert r1.cached is False

        # Same time — cache hit
        r2 = analyzer.analyze_whale_movements(metrics)
        assert r2.cached is True

        # Advance past TTL
        t[0] = 200.0
        r3 = analyzer.analyze_whale_movements(metrics)
        assert r3.cached is False  # Fresh call


# =========================================================================
# analyze_whale_movements
# =========================================================================


class TestAnalyzeWhaleMovements:
    def test_returns_signal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        analyzer = OnChainLLMAnalyzer()
        _patch_anthropic(
            monkeypatch,
            {
                "sentiment": 0.7,
                "confidence": 0.85,
                "classification": "accumulation",
                "reasoning": "Large whale buys",
            },
        )

        sig = analyzer.analyze_whale_movements(
            {
                "large_tx_count": 200,
                "whale_balance_change": 1000,
                "exchange_deposits": 500,
            }
        )
        assert sig.sentiment == 0.7
        assert sig.confidence == 0.85
        assert sig.classification == "accumulation"


# =========================================================================
# analyze_exchange_flows
# =========================================================================


class TestAnalyzeExchangeFlows:
    def test_returns_classification(self, monkeypatch: pytest.MonkeyPatch) -> None:
        analyzer = OnChainLLMAnalyzer()
        _patch_anthropic(
            monkeypatch,
            {
                "sentiment": -0.6,
                "confidence": 0.7,
                "classification": "distribution",
                "reasoning": "Heavy exchange inflows",
            },
        )

        sig = analyzer.analyze_exchange_flows(
            inflow=5_000_000,
            outflow=2_000_000,
            net_flow=3_000_000,
            reserve_change=0.05,
        )
        assert sig.classification == "distribution"
        assert sig.sentiment == -0.6


# =========================================================================
# analyze_network_health
# =========================================================================


class TestAnalyzeNetworkHealth:
    def test_returns_signal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        analyzer = OnChainLLMAnalyzer()
        _patch_anthropic(
            monkeypatch,
            {
                "sentiment": 0.4,
                "confidence": 0.5,
                "classification": "neutral",
                "reasoning": "Healthy network",
            },
        )

        sig = analyzer.analyze_network_health(
            hashrate=600.0,
            active_addresses=1_000_000,
            mempool_size=50_000,
            avg_fee=5.0,
        )
        assert sig.sentiment == 0.4
        assert sig.classification == "neutral"


# =========================================================================
# extract_features
# =========================================================================


class TestExtractFeatures:
    def test_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns dict with 4 expected keys."""
        analyzer = OnChainLLMAnalyzer()

        # Mock all three analysis methods
        monkeypatch.setattr(
            analyzer,
            "analyze_whale_movements",
            lambda m: OnChainSignal(sentiment=0.5, confidence=0.8, classification="accumulation"),
        )
        monkeypatch.setattr(
            analyzer,
            "analyze_exchange_flows",
            lambda **kw: OnChainSignal(
                sentiment=-0.3, confidence=0.6, classification="distribution"
            ),
        )
        monkeypatch.setattr(
            analyzer,
            "analyze_network_health",
            lambda **kw: OnChainSignal(sentiment=0.2, confidence=0.5, classification="neutral"),
        )

        features = analyzer.extract_features(
            {
                "whale_metrics": {"large_tx_count": 100},
                "exchange_inflow": 1_000_000,
                "exchange_outflow": 800_000,
                "net_flow": 200_000,
                "hashrate": 500,
                "active_addresses": 900_000,
            }
        )

        assert set(features.keys()) == {
            "onchain_sentiment",
            "whale_activity_score",
            "exchange_flow_signal",
            "network_health_score",
        }

    def test_values_range(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """All values in expected ranges."""
        analyzer = OnChainLLMAnalyzer()

        monkeypatch.setattr(
            analyzer,
            "analyze_whale_movements",
            lambda m: OnChainSignal(sentiment=0.8, confidence=0.9, classification="accumulation"),
        )
        monkeypatch.setattr(
            analyzer,
            "analyze_exchange_flows",
            lambda **kw: OnChainSignal(
                sentiment=0.6, confidence=0.7, classification="accumulation"
            ),
        )
        monkeypatch.setattr(
            analyzer,
            "analyze_network_health",
            lambda **kw: OnChainSignal(sentiment=0.4, confidence=0.6, classification="neutral"),
        )

        features = analyzer.extract_features({})

        # onchain_sentiment: average of (0.8 + 0.6 + 0.4)/3 = 0.6
        assert -1.0 <= features["onchain_sentiment"] <= 1.0
        assert features["onchain_sentiment"] == pytest.approx(0.6, abs=0.01)

        # whale_activity_score: (0.8 + 1) / 2 = 0.9
        assert 0.0 <= features["whale_activity_score"] <= 1.0
        assert features["whale_activity_score"] == pytest.approx(0.9, abs=0.01)

        # exchange_flow_signal: accumulation → 1
        assert features["exchange_flow_signal"] == 1.0

        # network_health_score: (0.4 + 1) / 2 = 0.7
        assert 0.0 <= features["network_health_score"] <= 1.0
        assert features["network_health_score"] == pytest.approx(0.7, abs=0.01)


# =========================================================================
# No anthropic fallback
# =========================================================================


class TestNoAnthropicFallback:
    def test_graceful_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns default signal when the Claude client cannot be
        instantiated.

        2026-04-23: post-CLI migration, sibyl.claude_cli.Anthropic()
        always constructs a ClaudeCliClient without raising — the failure
        mode moved to invocation time (subprocess errors). Simulate by
        patching the factory to raise ImportError, which mirrors the
        'backend completely unavailable' condition the original test
        wanted to cover.
        """
        analyzer = OnChainLLMAnalyzer()

        def raising_factory(*_args, **_kwargs):
            raise ImportError("claude backend unavailable")

        monkeypatch.setattr("sibyl.claude_cli.Anthropic", raising_factory)

        sig = analyzer.analyze_whale_movements({"large_tx_count": 100})
        # The analyzer returns the default signal on any backend failure.
        assert sig.sentiment == 0.0
        assert sig.classification == "neutral"
