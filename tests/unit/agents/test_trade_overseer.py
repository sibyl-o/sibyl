"""Tests for ClaudeTradingOverseer — pre-trade decision review."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from sibyl.agents.trade_overseer import (
    ClaudeTradingOverseer,
    OverseerConfig,
    OverseerDecision,
)
from sibyl.markets.base import Side
from sibyl.trading.signal import Signal


# ============================================================
# Helpers
# ============================================================


def _make_signal(
    *,
    contract_id: str = "KXBTC-2603-UP",
    side: Side = Side.YES,
    quantity: int = 10,
    price_cents: int = 62,
    edge_cents: int = 7,
    model_prob: float = 0.69,
    confidence: float = 0.82,
    strategy: str = "directional",
) -> Signal:
    """Create a Signal for testing.

    Also sets market_price_cents attribute used by the overseer prompt.
    """
    sig = Signal(
        contract_id=contract_id,
        side=side,
        quantity=quantity,
        price_cents=price_cents,
        edge_cents=edge_cents,
        model_prob=model_prob,
        confidence=confidence,
        strategy=strategy,
    )
    # The overseer references signal.market_price_cents in the LLM prompt
    sig.market_price_cents = price_cents  # type: ignore[attr-defined]
    return sig


def _mock_anthropic_response(data: dict) -> MagicMock:
    """Create a mock anthropic response with text content."""
    content_block = MagicMock()
    content_block.text = json.dumps(data)
    response = MagicMock()
    response.content = [content_block]
    return response


# ============================================================
# Init Tests
# ============================================================


class TestInit:
    """ClaudeTradingOverseer initialization."""

    def test_default_config_disabled(self):
        """Default config has enabled=False."""
        overseer = ClaudeTradingOverseer()

        assert overseer._config.enabled is False
        assert overseer._config.mode == "advisory"
        assert overseer.decision_count == 0

    def test_enables_when_config_and_key(self):
        """Enabled when config.enabled=True and API key present."""
        config = OverseerConfig(api_key="sk-test", enabled=True)

        with patch("sibyl.agents.trade_overseer._HAS_ANTHROPIC", True):
            with patch("sibyl.agents.trade_overseer.anthropic") as mock_mod:
                overseer = ClaudeTradingOverseer(config=config)

        assert overseer._use_llm is True

    def test_disabled_without_api_key(self):
        """LLM disabled when no API key."""
        config = OverseerConfig(api_key="", enabled=True)

        with patch.dict("os.environ", {}, clear=True):
            overseer = ClaudeTradingOverseer(config=config)

        assert overseer._use_llm is False


# ============================================================
# evaluate Tests
# ============================================================


class TestEvaluate:
    """Signal evaluation logic."""

    def test_approve_when_disabled(self):
        """Returns approve immediately when overseer disabled."""
        overseer = ClaudeTradingOverseer()  # disabled by default
        signal = _make_signal()

        decision = overseer.evaluate(signal, domain="crypto")

        assert decision.decision == "approve"
        assert decision.adjusted_quantity == signal.quantity
        assert decision.reasoning == "Overseer disabled"

    def test_approve_small_edge_below_threshold(self):
        """Small edge below min_edge_cents_to_review gets auto-approved."""
        config = OverseerConfig(enabled=True, min_edge_cents_to_review=5)
        overseer = ClaudeTradingOverseer(config=config)

        signal = _make_signal(edge_cents=2)  # Below threshold of 5
        decision = overseer.evaluate(signal, domain="crypto")

        assert decision.decision == "approve"
        assert decision.reasoning == "Edge below review threshold"

    def test_heuristic_used_when_llm_unavailable(self):
        """Falls back to heuristic when LLM not available."""
        config = OverseerConfig(enabled=True, min_edge_cents_to_review=3)
        overseer = ClaudeTradingOverseer(config=config)
        # _use_llm is False by default (no api key)

        signal = _make_signal(edge_cents=10)
        decision = overseer.evaluate(signal, domain="crypto")

        assert decision.used_llm is False


# ============================================================
# _evaluate_heuristic Tests
# ============================================================


class TestEvaluateHeuristic:
    """Rule-based signal evaluation."""

    def test_flags_extreme_edge(self):
        """Edge > 25 cents flagged as possible data error."""
        config = OverseerConfig(enabled=True)
        overseer = ClaudeTradingOverseer(config=config)

        signal = _make_signal(edge_cents=30)
        decision = overseer._evaluate_heuristic(signal, "crypto")

        assert any("Extreme edge" in f for f in decision.risk_flags)

    def test_flags_extreme_probability_high(self):
        """Model prob > 0.95 flagged."""
        config = OverseerConfig(enabled=True)
        overseer = ClaudeTradingOverseer(config=config)

        signal = _make_signal(model_prob=0.97)
        decision = overseer._evaluate_heuristic(signal, "crypto")

        assert any("Extreme probability" in f for f in decision.risk_flags)

    def test_flags_extreme_probability_low(self):
        """Model prob < 0.05 flagged."""
        config = OverseerConfig(enabled=True)
        overseer = ClaudeTradingOverseer(config=config)

        signal = _make_signal(model_prob=0.03)
        decision = overseer._evaluate_heuristic(signal, "crypto")

        assert any("Extreme probability" in f for f in decision.risk_flags)

    def test_flags_large_quantity(self):
        """Quantity > 100 flagged and reduced."""
        config = OverseerConfig(enabled=True)
        overseer = ClaudeTradingOverseer(config=config)

        signal = _make_signal(quantity=150, edge_cents=5)
        decision = overseer._evaluate_heuristic(signal, "crypto")

        assert any("Large quantity" in f for f in decision.risk_flags)
        assert decision.decision == "reduce"
        assert decision.adjusted_quantity <= 100

    def test_reduces_quantity_multiple_flags(self):
        """Two or more flags reduce quantity by half."""
        config = OverseerConfig(enabled=True)
        overseer = ClaudeTradingOverseer(config=config)

        # Extreme edge + extreme probability = 2 flags
        signal = _make_signal(edge_cents=30, model_prob=0.97, quantity=50)
        decision = overseer._evaluate_heuristic(signal, "crypto")

        assert decision.decision == "reduce"
        assert decision.adjusted_quantity == 25  # 50 // 2

    def test_approve_clean_signal(self):
        """Normal signal passes heuristic checks."""
        config = OverseerConfig(enabled=True)
        overseer = ClaudeTradingOverseer(config=config)

        signal = _make_signal(edge_cents=7, model_prob=0.69, quantity=10)
        decision = overseer._evaluate_heuristic(signal, "crypto")

        assert decision.decision == "approve"
        assert decision.risk_flags == []
        assert decision.reasoning == "Passed heuristic checks"

    def test_heuristic_confidence_is_low(self):
        """Heuristic confidence is 0.4."""
        config = OverseerConfig(enabled=True)
        overseer = ClaudeTradingOverseer(config=config)

        decision = overseer._evaluate_heuristic(_make_signal(), "crypto")
        assert decision.confidence == 0.4


# ============================================================
# _evaluate_llm Tests
# ============================================================


class TestEvaluateLLM:
    """Claude-powered evaluation (mocked)."""

    @patch("sibyl.agents.trade_overseer._HAS_ANTHROPIC", True)
    def test_evaluate_llm_parses_response(self):
        """Parses Claude JSON response into OverseerDecision."""
        config = OverseerConfig(api_key="sk-test", enabled=True)
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response(
            {
                "decision": "reduce",
                "adjusted_quantity": 5,
                "reasoning": "Large position relative to liquidity",
                "risk_flags": ["Low liquidity"],
                "confidence": 0.75,
            }
        )

        with patch("sibyl.agents.trade_overseer.anthropic") as mock_mod:
            mock_mod.Anthropic.return_value = mock_client
            overseer = ClaudeTradingOverseer(config=config)

        overseer._client = mock_client
        overseer._use_llm = True

        signal = _make_signal(quantity=10)
        decision = overseer._evaluate_llm(signal, "crypto", "")

        assert decision.decision == "reduce"
        assert decision.adjusted_quantity == 5
        assert decision.reasoning == "Large position relative to liquidity"
        assert decision.risk_flags == ["Low liquidity"]
        assert decision.confidence == 0.75
        assert decision.used_llm is True

    @patch("sibyl.agents.trade_overseer._HAS_ANTHROPIC", True)
    def test_evaluate_llm_caps_adjusted_quantity(self):
        """adjusted_quantity cannot exceed signal quantity."""
        config = OverseerConfig(api_key="sk-test", enabled=True)
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response(
            {
                "decision": "approve",
                "adjusted_quantity": 999,  # Exceeds signal.quantity=10
                "confidence": 0.9,
            }
        )

        with patch("sibyl.agents.trade_overseer.anthropic") as mock_mod:
            mock_mod.Anthropic.return_value = mock_client
            overseer = ClaudeTradingOverseer(config=config)

        overseer._client = mock_client
        overseer._use_llm = True

        signal = _make_signal(quantity=10)
        decision = overseer._evaluate_llm(signal, "crypto", "")

        assert decision.adjusted_quantity == 10  # Capped to signal.quantity

    @patch("sibyl.agents.trade_overseer._HAS_ANTHROPIC", True)
    def test_evaluate_llm_falls_back_on_exception(self):
        """Falls back to heuristic when Claude call fails."""
        config = OverseerConfig(api_key="sk-test", enabled=True, min_edge_cents_to_review=3)
        mock_client = MagicMock()
        mock_client.messages.create.side_effect = Exception("API timeout")

        with patch("sibyl.agents.trade_overseer.anthropic") as mock_mod:
            mock_mod.Anthropic.return_value = mock_client
            overseer = ClaudeTradingOverseer(config=config)

        overseer._client = mock_client
        overseer._use_llm = True

        signal = _make_signal(edge_cents=10)
        decision = overseer.evaluate(signal, domain="crypto")

        assert decision.used_llm is False

    @patch("sibyl.agents.trade_overseer._HAS_ANTHROPIC", True)
    def test_evaluate_llm_tracks_cost(self):
        """Each LLM evaluation increments daily cost."""
        config = OverseerConfig(api_key="sk-test", enabled=True)
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response(
            {
                "decision": "approve",
                "adjusted_quantity": 10,
                "confidence": 0.8,
            }
        )

        with patch("sibyl.agents.trade_overseer.anthropic") as mock_mod:
            mock_mod.Anthropic.return_value = mock_client
            overseer = ClaudeTradingOverseer(config=config)

        overseer._client = mock_client
        overseer._use_llm = True

        assert overseer.daily_cost_usd == 0.0
        overseer._evaluate_llm(_make_signal(), "crypto", "")
        assert overseer.daily_cost_usd > 0.0


# ============================================================
# should_block Tests
# ============================================================


class TestShouldBlock:
    """Trade blocking logic based on mode."""

    def test_advisory_never_blocks(self):
        """Advisory mode never blocks, even on reject."""
        config = OverseerConfig(enabled=True, mode="advisory")
        overseer = ClaudeTradingOverseer(config=config)

        reject_decision = OverseerDecision(
            contract_id="X",
            decision="reject",
        )
        assert overseer.should_block(reject_decision) is False

    def test_blocking_blocks_reject(self):
        """Blocking mode blocks rejected trades."""
        config = OverseerConfig(enabled=True, mode="blocking")
        overseer = ClaudeTradingOverseer(config=config)

        reject_decision = OverseerDecision(
            contract_id="X",
            decision="reject",
        )
        assert overseer.should_block(reject_decision) is True

    def test_blocking_allows_approve(self):
        """Blocking mode allows approved trades."""
        config = OverseerConfig(enabled=True, mode="blocking")
        overseer = ClaudeTradingOverseer(config=config)

        approve_decision = OverseerDecision(
            contract_id="X",
            decision="approve",
        )
        assert overseer.should_block(approve_decision) is False

    def test_blocking_allows_reduce(self):
        """Blocking mode allows reduced trades (not rejected)."""
        config = OverseerConfig(enabled=True, mode="blocking")
        overseer = ClaudeTradingOverseer(config=config)

        reduce_decision = OverseerDecision(
            contract_id="X",
            decision="reduce",
        )
        assert overseer.should_block(reduce_decision) is False


# ============================================================
# Properties Tests
# ============================================================


class TestProperties:
    """Decision tracking properties."""

    def test_decision_count(self):
        """decision_count tracks evaluated signals."""
        config = OverseerConfig(enabled=True, min_edge_cents_to_review=0)
        overseer = ClaudeTradingOverseer(config=config)

        assert overseer.decision_count == 0
        overseer.evaluate(_make_signal(), domain="crypto")
        assert overseer.decision_count == 1
        overseer.evaluate(_make_signal(), domain="nfl")
        assert overseer.decision_count == 2

    def test_rejection_rate_no_decisions(self):
        """Rejection rate is 0.0 with no decisions."""
        overseer = ClaudeTradingOverseer()
        assert overseer.rejection_rate == 0.0

    def test_rejection_rate_computes_correctly(self):
        """Rejection rate = rejects / total."""
        config = OverseerConfig(enabled=True, min_edge_cents_to_review=0)
        overseer = ClaudeTradingOverseer(config=config)

        # Manually add decisions to control outcomes
        overseer._decisions.append(OverseerDecision(contract_id="A", decision="approve"))
        overseer._decisions.append(OverseerDecision(contract_id="B", decision="reject"))
        overseer._decisions.append(OverseerDecision(contract_id="C", decision="approve"))
        overseer._decisions.append(OverseerDecision(contract_id="D", decision="reject"))

        assert overseer.rejection_rate == pytest.approx(0.5)

    def test_daily_cost_starts_zero(self):
        """Daily cost starts at zero."""
        overseer = ClaudeTradingOverseer()
        assert overseer.daily_cost_usd == 0.0
