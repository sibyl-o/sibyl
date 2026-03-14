"""Tests for LLM zero-shot stock predictor."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.equities.llm_zero_shot import (
    LLMZeroShotConfig,
    LLMZeroShotPrediction,
    LLMZeroShotPredictor,
)


# ------------------------------------------------------------------ #
#  LLMZeroShotConfig                                                  #
# ------------------------------------------------------------------ #


class TestConfig:
    def test_defaults(self) -> None:
        cfg = LLMZeroShotConfig()
        assert cfg.model_name == "claude-haiku-4-5-20251001"
        assert cfg.temperature == 0.3
        assert cfg.max_tokens == 512
        assert cfg.market_context_fields == ("price", "volume", "sector", "market_cap")
        assert cfg.confidence_threshold == 0.6

    def test_custom_values(self) -> None:
        cfg = LLMZeroShotConfig(
            model_name="claude-sonnet-4-20250514",
            temperature=0.1,
            max_tokens=256,
            market_context_fields=("price",),
            confidence_threshold=0.8,
        )
        assert cfg.model_name == "claude-sonnet-4-20250514"
        assert cfg.temperature == 0.1
        assert cfg.max_tokens == 256
        assert cfg.market_context_fields == ("price",)
        assert cfg.confidence_threshold == 0.8

    def test_frozen(self) -> None:
        cfg = LLMZeroShotConfig()
        with pytest.raises(FrozenInstanceError):
            cfg.temperature = 0.9  # type: ignore[misc]


# ------------------------------------------------------------------ #
#  LLMZeroShotPrediction                                              #
# ------------------------------------------------------------------ #


class TestPrediction:
    def test_defaults(self) -> None:
        pred = LLMZeroShotPrediction()
        assert pred.direction == "neutral"
        assert pred.confidence == 0.0
        assert pred.reasoning == ""
        assert pred.raw_response == ""

    def test_custom_values(self) -> None:
        pred = LLMZeroShotPrediction(
            direction="up",
            confidence=0.85,
            reasoning="Strong momentum",
            raw_response='{"direction":"up"}',
        )
        assert pred.direction == "up"
        assert pred.confidence == 0.85
        assert pred.reasoning == "Strong momentum"

    def test_mutable(self) -> None:
        pred = LLMZeroShotPrediction()
        pred.direction = "down"
        pred.confidence = 0.7
        assert pred.direction == "down"
        assert pred.confidence == 0.7


# ------------------------------------------------------------------ #
#  build_prompt                                                       #
# ------------------------------------------------------------------ #


class TestBuildPrompt:
    def test_includes_ticker(self) -> None:
        predictor = _make_predictor()
        prompt = predictor.build_prompt("AAPL", {})
        assert "AAPL" in prompt

    def test_includes_context_fields(self) -> None:
        predictor = _make_predictor()
        ctx = {"price": 185.0, "volume": 50_000_000, "sector": "Technology"}
        prompt = predictor.build_prompt("MSFT", ctx)
        assert "price: 185.0" in prompt
        assert "volume: 50000000" in prompt
        assert "sector: Technology" in prompt

    def test_includes_extra_fields(self) -> None:
        predictor = _make_predictor()
        ctx = {"price": 100.0, "beta": 1.2}
        prompt = predictor.build_prompt("TSLA", ctx)
        assert "beta: 1.2" in prompt

    def test_skips_none_values(self) -> None:
        predictor = _make_predictor()
        ctx = {"price": None, "volume": 1000}
        prompt = predictor.build_prompt("GOOG", ctx)
        assert "price: None" not in prompt
        assert "volume: 1000" in prompt

    def test_empty_context_shows_no_data(self) -> None:
        predictor = _make_predictor()
        prompt = predictor.build_prompt("XYZ", {})
        assert "no data available" in prompt

    def test_asks_for_json_response(self) -> None:
        predictor = _make_predictor()
        prompt = predictor.build_prompt("AAPL", {"price": 100})
        assert "JSON" in prompt
        assert "direction" in prompt
        assert "confidence" in prompt
        assert "reasoning" in prompt


# ------------------------------------------------------------------ #
#  parse_response                                                     #
# ------------------------------------------------------------------ #


class TestParseResponse:
    def test_valid_json(self) -> None:
        predictor = _make_predictor()
        resp = json.dumps(
            {"direction": "up", "confidence": 0.82, "reasoning": "Strong earnings"}
        )
        result = predictor.parse_response(resp)
        assert result.direction == "up"
        assert result.confidence == 0.82
        assert result.reasoning == "Strong earnings"
        assert result.raw_response == resp

    def test_malformed_json_returns_neutral(self) -> None:
        predictor = _make_predictor()
        result = predictor.parse_response("this is not json at all")
        assert result.direction == "neutral"
        assert result.confidence == 0.0
        assert "Failed to parse" in result.reasoning

    def test_missing_direction_defaults_neutral(self) -> None:
        predictor = _make_predictor()
        resp = json.dumps({"confidence": 0.5, "reasoning": "Uncertain"})
        result = predictor.parse_response(resp)
        assert result.direction == "neutral"

    def test_missing_confidence_defaults_zero(self) -> None:
        predictor = _make_predictor()
        resp = json.dumps({"direction": "up", "reasoning": "Good"})
        result = predictor.parse_response(resp)
        assert result.confidence == 0.0

    def test_missing_reasoning_defaults_empty(self) -> None:
        predictor = _make_predictor()
        resp = json.dumps({"direction": "down", "confidence": 0.7})
        result = predictor.parse_response(resp)
        assert result.reasoning == ""

    def test_invalid_direction_falls_back_neutral(self) -> None:
        predictor = _make_predictor()
        resp = json.dumps({"direction": "sideways", "confidence": 0.5})
        result = predictor.parse_response(resp)
        assert result.direction == "neutral"

    def test_confidence_clamped_above_one(self) -> None:
        predictor = _make_predictor()
        resp = json.dumps({"direction": "up", "confidence": 1.5})
        result = predictor.parse_response(resp)
        assert result.confidence == 1.0

    def test_confidence_clamped_below_zero(self) -> None:
        predictor = _make_predictor()
        resp = json.dumps({"direction": "down", "confidence": -0.3})
        result = predictor.parse_response(resp)
        assert result.confidence == 0.0

    def test_code_fenced_json(self) -> None:
        predictor = _make_predictor()
        raw = json.dumps({"direction": "down", "confidence": 0.6, "reasoning": "Weak"})
        fenced = f"```json\n{raw}\n```"
        result = predictor.parse_response(fenced)
        assert result.direction == "down"
        assert result.confidence == 0.6

    def test_empty_string_returns_neutral(self) -> None:
        predictor = _make_predictor()
        result = predictor.parse_response("")
        assert result.direction == "neutral"
        assert result.confidence == 0.0

    def test_non_numeric_confidence(self) -> None:
        predictor = _make_predictor()
        resp = json.dumps({"direction": "up", "confidence": "high"})
        result = predictor.parse_response(resp)
        assert result.confidence == 0.0


# ------------------------------------------------------------------ #
#  predict (mocked client)                                            #
# ------------------------------------------------------------------ #


class TestPredict:
    def test_predict_calls_llm_and_returns_result(self) -> None:
        predictor = _make_predictor()
        mock_client = MagicMock()
        predictor._client = mock_client

        response_json = json.dumps(
            {"direction": "up", "confidence": 0.75, "reasoning": "Bullish signal"}
        )
        mock_block = MagicMock()
        mock_block.text = response_json
        mock_response = MagicMock()
        mock_response.content = [mock_block]
        mock_client.messages.create.return_value = mock_response

        result = predictor.predict("AAPL", {"price": 185.0})
        assert result.direction == "up"
        assert result.confidence == 0.75
        assert result.reasoning == "Bullish signal"

        # Verify the client was called
        mock_client.messages.create.assert_called_once()
        call_kwargs = mock_client.messages.create.call_args[1]
        assert call_kwargs["model"] == "claude-haiku-4-5-20251001"
        assert call_kwargs["max_tokens"] == 512

    def test_predict_raises_without_client(self) -> None:
        predictor = _make_predictor()
        predictor._client = None
        with pytest.raises(RuntimeError, match="anthropic package is required"):
            predictor.predict("AAPL", {"price": 100})

    def test_predict_with_custom_config(self) -> None:
        cfg = LLMZeroShotConfig(model_name="claude-sonnet-4-20250514", temperature=0.1)
        predictor = _make_predictor(cfg)
        mock_client = MagicMock()
        predictor._client = mock_client

        response_json = json.dumps(
            {"direction": "down", "confidence": 0.9, "reasoning": "Bearish"}
        )
        mock_block = MagicMock()
        mock_block.text = response_json
        mock_response = MagicMock()
        mock_response.content = [mock_block]
        mock_client.messages.create.return_value = mock_response

        result = predictor.predict("TSLA", {"price": 250.0})
        assert result.direction == "down"

        call_kwargs = mock_client.messages.create.call_args[1]
        assert call_kwargs["model"] == "claude-sonnet-4-20250514"
        assert call_kwargs["temperature"] == 0.1


# ------------------------------------------------------------------ #
#  batch_predict                                                      #
# ------------------------------------------------------------------ #


class TestBatchPredict:
    def test_batch_predict_multiple_tickers(self) -> None:
        predictor = _make_predictor()
        mock_client = MagicMock()
        predictor._client = mock_client

        # Return different predictions per call
        responses = [
            json.dumps({"direction": "up", "confidence": 0.8, "reasoning": "Bull"}),
            json.dumps({"direction": "down", "confidence": 0.6, "reasoning": "Bear"}),
        ]
        blocks = []
        for r in responses:
            mock_block = MagicMock()
            mock_block.text = r
            mock_resp = MagicMock()
            mock_resp.content = [mock_block]
            blocks.append(mock_resp)

        mock_client.messages.create.side_effect = blocks

        results = predictor.batch_predict(
            ["AAPL", "TSLA"],
            {"AAPL": {"price": 185}, "TSLA": {"price": 250}},
        )
        assert len(results) == 2
        assert results["AAPL"].direction == "up"
        assert results["TSLA"].direction == "down"

    def test_batch_predict_handles_failure(self) -> None:
        predictor = _make_predictor()
        mock_client = MagicMock()
        predictor._client = mock_client

        mock_client.messages.create.side_effect = Exception("API down")

        results = predictor.batch_predict(
            ["AAPL"],
            {"AAPL": {"price": 100}},
        )
        assert results["AAPL"].direction == "neutral"
        assert results["AAPL"].confidence == 0.0

    def test_batch_predict_missing_context(self) -> None:
        predictor = _make_predictor()
        mock_client = MagicMock()
        predictor._client = mock_client

        response_json = json.dumps(
            {"direction": "neutral", "confidence": 0.3, "reasoning": "No data"}
        )
        mock_block = MagicMock()
        mock_block.text = response_json
        mock_response = MagicMock()
        mock_response.content = [mock_block]
        mock_client.messages.create.return_value = mock_response

        # Ticker not in market_contexts — should get empty dict
        results = predictor.batch_predict(["AAPL"], {})
        assert "AAPL" in results
        assert results["AAPL"].direction == "neutral"


# ------------------------------------------------------------------ #
#  Helpers                                                            #
# ------------------------------------------------------------------ #


def _make_predictor(config: LLMZeroShotConfig | None = None) -> LLMZeroShotPredictor:
    """Create a predictor with anthropic import bypassed."""
    with patch.dict("sys.modules", {"anthropic": MagicMock()}):
        predictor = LLMZeroShotPredictor(config)
    # Reset client to None by default — individual tests set it up as needed
    predictor._client = None
    return predictor
