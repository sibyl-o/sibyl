"""Tests for MarketConditionedPrompter."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.shared.conditioned_prompting import (
    ConditionedPrediction,
    ConditionedPromptConfig,
    MarketConditionedPrompter,
    MarketState,
)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestConfig:
    """ConditionedPromptConfig defaults and immutability."""

    def test_defaults(self):
        cfg = ConditionedPromptConfig()
        assert cfg.model_name == "claude-haiku-4-5-20251001"
        assert cfg.temperature == 0.3
        assert cfg.max_tokens == 512
        assert cfg.market_context_fields == ("price", "volume", "spread", "regime")
        assert cfg.confidence_threshold == 0.6

    def test_custom_values(self):
        cfg = ConditionedPromptConfig(
            model_name="claude-sonnet-4-20250514",
            temperature=0.7,
            max_tokens=1024,
            market_context_fields=("price", "spread"),
            confidence_threshold=0.8,
        )
        assert cfg.model_name == "claude-sonnet-4-20250514"
        assert cfg.temperature == 0.7
        assert cfg.max_tokens == 1024
        assert cfg.market_context_fields == ("price", "spread")
        assert cfg.confidence_threshold == 0.8

    def test_frozen(self):
        cfg = ConditionedPromptConfig()
        with pytest.raises(FrozenInstanceError):
            cfg.temperature = 0.9  # type: ignore[misc]


# ---------------------------------------------------------------------------
# MarketState
# ---------------------------------------------------------------------------


class TestMarketState:
    """MarketState construction and defaults."""

    def test_defaults(self):
        state = MarketState(price=50.0, volume=1000.0, spread=2.0)
        assert state.price == 50.0
        assert state.volume == 1000.0
        assert state.spread == 2.0
        assert state.regime == "normal"
        assert state.additional == {}

    def test_with_additional(self):
        state = MarketState(
            price=65.0,
            volume=5000.0,
            spread=1.5,
            regime="volatile",
            additional={"vpin": 0.85, "oi": 25000.0},
        )
        assert state.regime == "volatile"
        assert state.additional["vpin"] == 0.85
        assert state.additional["oi"] == 25000.0

    def test_frozen(self):
        state = MarketState(price=50.0, volume=1000.0, spread=2.0)
        with pytest.raises(FrozenInstanceError):
            state.price = 60.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


class TestResult:
    """ConditionedPrediction is mutable and stores all fields."""

    def test_fields(self):
        pred = ConditionedPrediction(
            probability=0.7,
            confidence=0.85,
            reasoning="Strong market signal",
            market_context_used=["price", "volume"],
            raw_response='{"probability": 0.7}',
        )
        assert pred.probability == 0.7
        assert pred.confidence == 0.85
        assert pred.reasoning == "Strong market signal"
        assert pred.market_context_used == ["price", "volume"]

    def test_mutable(self):
        pred = ConditionedPrediction(
            probability=0.5,
            confidence=0.5,
            reasoning="",
            market_context_used=[],
            raw_response="",
        )
        pred.probability = 0.8
        assert pred.probability == 0.8


# ---------------------------------------------------------------------------
# build_prompt
# ---------------------------------------------------------------------------


class TestBuildPrompt:
    """Prompt construction includes contract title and market state."""

    @pytest.fixture()
    def prompter(self):
        return MarketConditionedPrompter()

    @pytest.fixture()
    def state(self):
        return MarketState(
            price=65.0,
            volume=12000.0,
            spread=2.0,
            regime="trending",
        )

    def test_includes_contract_title(self, prompter, state):
        prompt = prompter.build_prompt("Will BTC exceed 70k?", state)
        assert "Will BTC exceed 70k?" in prompt

    def test_includes_price(self, prompter, state):
        prompt = prompter.build_prompt("Test contract", state)
        assert "65.0" in prompt

    def test_includes_volume(self, prompter, state):
        prompt = prompter.build_prompt("Test contract", state)
        assert "12,000" in prompt

    def test_includes_spread(self, prompter, state):
        prompt = prompter.build_prompt("Test contract", state)
        assert "2.0" in prompt

    def test_includes_regime(self, prompter, state):
        prompt = prompter.build_prompt("Test contract", state)
        assert "trending" in prompt

    def test_asks_for_json(self, prompter, state):
        prompt = prompter.build_prompt("Test contract", state)
        assert "JSON" in prompt
        assert "probability" in prompt
        assert "confidence" in prompt
        assert "reasoning" in prompt


# ---------------------------------------------------------------------------
# format_market_context
# ---------------------------------------------------------------------------


class TestFormatMarketContext:
    """Market context formatting includes all configured fields."""

    def test_all_fields_present(self):
        prompter = MarketConditionedPrompter()
        state = MarketState(
            price=55.0, volume=8000.0, spread=3.0, regime="volatile"
        )
        ctx = prompter.format_market_context(state)
        assert "55.0" in ctx
        assert "8,000" in ctx
        assert "3.0" in ctx
        assert "volatile" in ctx

    def test_additional_fields(self):
        prompter = MarketConditionedPrompter()
        state = MarketState(
            price=50.0,
            volume=1000.0,
            spread=1.0,
            additional={"vpin": 0.75, "momentum": -0.12},
        )
        ctx = prompter.format_market_context(state)
        assert "vpin" in ctx
        assert "0.7500" in ctx
        assert "momentum" in ctx
        assert "-0.1200" in ctx

    def test_subset_fields(self):
        cfg = ConditionedPromptConfig(market_context_fields=("price",))
        prompter = MarketConditionedPrompter(config=cfg)
        state = MarketState(price=42.0, volume=5000.0, spread=1.5)
        ctx = prompter.format_market_context(state)
        assert "42.0" in ctx
        assert "Volume" not in ctx
        assert "Spread" not in ctx


# ---------------------------------------------------------------------------
# parse_response
# ---------------------------------------------------------------------------


class TestParseResponse:
    """Response parsing handles valid JSON, malformed, and edge cases."""

    @pytest.fixture()
    def prompter(self):
        return MarketConditionedPrompter()

    def test_valid_json(self, prompter):
        resp = json.dumps(
            {"probability": 0.72, "confidence": 0.85, "reasoning": "Strong signal"}
        )
        pred = prompter.parse_response(resp)
        assert pred.probability == pytest.approx(0.72)
        assert pred.confidence == pytest.approx(0.85)
        assert pred.reasoning == "Strong signal"

    def test_malformed_json(self, prompter):
        pred = prompter.parse_response("this is not json at all")
        assert pred.probability == 0.5
        assert pred.confidence == 0.0
        assert "Failed to parse" in pred.reasoning

    def test_missing_fields(self, prompter):
        resp = json.dumps({"probability": 0.6})
        pred = prompter.parse_response(resp)
        assert pred.probability == pytest.approx(0.6)
        assert pred.confidence == 0.0
        assert pred.reasoning == ""

    def test_probability_clamped_high(self, prompter):
        resp = json.dumps({"probability": 1.5, "confidence": 0.9, "reasoning": ""})
        pred = prompter.parse_response(resp)
        assert pred.probability == 1.0

    def test_probability_clamped_low(self, prompter):
        resp = json.dumps({"probability": -0.3, "confidence": 0.5, "reasoning": ""})
        pred = prompter.parse_response(resp)
        assert pred.probability == 0.0

    def test_confidence_clamped(self, prompter):
        resp = json.dumps({"probability": 0.5, "confidence": 2.0, "reasoning": ""})
        pred = prompter.parse_response(resp)
        assert pred.confidence == 1.0


# ---------------------------------------------------------------------------
# predict (mocked client)
# ---------------------------------------------------------------------------


class TestPredict:
    """Predict calls LLM and parses response."""

    def _make_prompter_with_mock(self):
        """Create a prompter with a mocked anthropic client."""
        prompter = MarketConditionedPrompter()
        mock_client = MagicMock()
        prompter._client = mock_client
        return prompter, mock_client

    def test_mocked_client_returns_prediction(self):
        prompter, mock_client = self._make_prompter_with_mock()

        resp_json = json.dumps(
            {"probability": 0.68, "confidence": 0.9, "reasoning": "Market bullish"}
        )
        mock_response = MagicMock()
        mock_response.content = [MagicMock(text=resp_json)]
        mock_client.messages.create.return_value = mock_response

        state = MarketState(price=60.0, volume=5000.0, spread=1.5)
        pred = prompter.predict("Will BTC hit 70k?", state)

        assert pred.probability == pytest.approx(0.68)
        assert pred.confidence == pytest.approx(0.9)
        assert pred.reasoning == "Market bullish"
        assert pred.raw_response == resp_json
        assert "price" in pred.market_context_used

    def test_correct_model_passed(self):
        cfg = ConditionedPromptConfig(model_name="claude-sonnet-4-20250514")
        prompter = MarketConditionedPrompter(config=cfg)
        mock_client = MagicMock()
        prompter._client = mock_client

        resp_json = json.dumps({"probability": 0.5, "confidence": 0.5, "reasoning": ""})
        mock_response = MagicMock()
        mock_response.content = [MagicMock(text=resp_json)]
        mock_client.messages.create.return_value = mock_response

        state = MarketState(price=50.0, volume=1000.0, spread=2.0)
        prompter.predict("Test", state)

        call_kwargs = mock_client.messages.create.call_args
        assert call_kwargs.kwargs["model"] == "claude-sonnet-4-20250514"


# ---------------------------------------------------------------------------
# batch_predict
# ---------------------------------------------------------------------------


class TestBatchPredict:
    """Batch prediction iterates over multiple contracts."""

    def test_multiple_contracts(self):
        prompter = MarketConditionedPrompter()
        mock_client = MagicMock()
        prompter._client = mock_client

        responses = [
            json.dumps({"probability": 0.7, "confidence": 0.8, "reasoning": "A"}),
            json.dumps({"probability": 0.3, "confidence": 0.6, "reasoning": "B"}),
        ]
        mock_response_1 = MagicMock()
        mock_response_1.content = [MagicMock(text=responses[0])]
        mock_response_2 = MagicMock()
        mock_response_2.content = [MagicMock(text=responses[1])]
        mock_client.messages.create.side_effect = [mock_response_1, mock_response_2]

        contracts = [
            ("Contract A", MarketState(price=60.0, volume=1000.0, spread=1.0)),
            ("Contract B", MarketState(price=40.0, volume=2000.0, spread=2.0)),
        ]
        results = prompter.batch_predict(contracts)

        assert len(results) == 2
        assert results[0].probability == pytest.approx(0.7)
        assert results[1].probability == pytest.approx(0.3)
        assert mock_client.messages.create.call_count == 2


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Edge cases and error handling."""

    def test_no_client_raises_runtime_error(self):
        prompter = MarketConditionedPrompter()
        prompter._client = None
        state = MarketState(price=50.0, volume=1000.0, spread=2.0)
        with pytest.raises(RuntimeError, match="anthropic package required"):
            prompter.predict("Test contract", state)

    def test_extreme_price_values(self):
        prompter = MarketConditionedPrompter()
        state = MarketState(price=1.0, volume=0.0, spread=0.0, regime="illiquid")
        ctx = prompter.format_market_context(state)
        assert "1.0" in ctx
        assert "illiquid" in ctx

    def test_extreme_high_price(self):
        prompter = MarketConditionedPrompter()
        state = MarketState(price=99.0, volume=1_000_000.0, spread=0.5)
        ctx = prompter.format_market_context(state)
        assert "99.0" in ctx

    def test_empty_contract_title(self):
        prompter = MarketConditionedPrompter()
        state = MarketState(price=50.0, volume=1000.0, spread=2.0)
        prompt = prompter.build_prompt("", state)
        assert "Contract: " in prompt
