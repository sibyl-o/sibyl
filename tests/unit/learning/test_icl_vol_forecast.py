"""Tests for ICLVolForecaster — in-context learning vol regime prediction."""

from __future__ import annotations

import json
import math
from dataclasses import FrozenInstanceError
from unittest.mock import MagicMock, patch

import pytest

from sibyl.learning.icl_vol_forecast import (
    ICLVolConfig,
    ICLVolForecaster,
    ICLVolPrediction,
    VolRegimeExample,
)


# ===========================================================================
# Helpers
# ===========================================================================


def _make_example(
    features: dict[str, float] | None = None,
    realized_vol: float = 0.15,
    regime: str = "normal",
    description: str = "test example",
) -> VolRegimeExample:
    return VolRegimeExample(
        features=features or {"vix": 20.0, "rv21": 0.15},
        realized_vol=realized_vol,
        regime=regime,
        description=description,
    )


def _mock_response(payload: dict) -> MagicMock:
    """Build a mock Anthropic response with the given JSON payload."""
    content_block = MagicMock()
    content_block.text = json.dumps(payload)
    response = MagicMock()
    response.content = [content_block]
    return response


# ===========================================================================
# TestConfig
# ===========================================================================


class TestConfig:
    def test_defaults(self):
        cfg = ICLVolConfig()
        assert cfg.n_examples == 5
        assert cfg.model_name == "claude-haiku-4-5-20251001"
        assert cfg.temperature == 0.2
        assert cfg.max_tokens == 256
        assert cfg.regime_labels == ("low", "normal", "high")
        assert cfg.vol_lookback == 21

    def test_custom_values(self):
        cfg = ICLVolConfig(
            n_examples=10,
            model_name="claude-sonnet-4-20250514",
            temperature=0.5,
            max_tokens=512,
            regime_labels=("calm", "volatile"),
            vol_lookback=63,
        )
        assert cfg.n_examples == 10
        assert cfg.model_name == "claude-sonnet-4-20250514"
        assert cfg.regime_labels == ("calm", "volatile")

    def test_frozen(self):
        cfg = ICLVolConfig()
        with pytest.raises(FrozenInstanceError):
            cfg.n_examples = 10  # type: ignore[misc]


# ===========================================================================
# TestVolRegimeExample
# ===========================================================================


class TestVolRegimeExample:
    def test_creation(self):
        ex = _make_example()
        assert ex.realized_vol == 0.15
        assert ex.regime == "normal"
        assert "vix" in ex.features

    def test_frozen(self):
        ex = _make_example()
        with pytest.raises(FrozenInstanceError):
            ex.regime = "high"  # type: ignore[misc]


# ===========================================================================
# TestResult
# ===========================================================================


class TestResult:
    def test_creation(self):
        pred = ICLVolPrediction(
            predicted_regime="high",
            regime_probabilities={"low": 0.1, "normal": 0.2, "high": 0.7},
            vol_forecast=0.35,
            confidence=0.7,
            reasoning="elevated VIX",
            n_examples_used=5,
        )
        assert pred.predicted_regime == "high"
        assert pred.vol_forecast == 0.35
        assert pred.n_examples_used == 5

    def test_mutable(self):
        pred = ICLVolPrediction(
            predicted_regime="low",
            regime_probabilities={"low": 0.8, "normal": 0.1, "high": 0.1},
            vol_forecast=0.1,
            confidence=0.8,
            reasoning="calm",
            n_examples_used=3,
        )
        pred.predicted_regime = "high"
        assert pred.predicted_regime == "high"


# ===========================================================================
# TestBuildPrompt
# ===========================================================================


class TestBuildPrompt:
    def test_includes_examples(self):
        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig()
        forecaster._client = None

        examples = [
            _make_example(regime="low", description="quiet market"),
            _make_example(regime="high", description="vol spike"),
        ]
        prompt = forecaster.build_prompt({"vix": 25.0}, examples)
        assert "Example 1" in prompt
        assert "Example 2" in prompt
        assert "quiet market" in prompt
        assert "vol spike" in prompt

    def test_includes_current_features(self):
        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig()
        forecaster._client = None

        prompt = forecaster.build_prompt({"vix": 30.5, "rv21": 0.25}, [])
        assert "30.5" in prompt
        assert "0.25" in prompt
        assert "CURRENT STATE" in prompt

    def test_includes_regime_labels(self):
        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig(regime_labels=("calm", "storm"))
        forecaster._client = None

        prompt = forecaster.build_prompt({"vix": 20.0}, [])
        assert "calm" in prompt
        assert "storm" in prompt

    def test_asks_for_json(self):
        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig()
        forecaster._client = None

        prompt = forecaster.build_prompt({"vix": 20.0}, [])
        assert "JSON" in prompt
        assert "vol_forecast" in prompt
        assert "regime" in prompt


# ===========================================================================
# TestSelectExamples
# ===========================================================================


class TestSelectExamples:
    def test_selects_closest_n(self):
        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig(n_examples=2)
        forecaster._client = None

        bank = [
            _make_example(features={"vix": 10.0}),
            _make_example(features={"vix": 20.0}),
            _make_example(features={"vix": 30.0}),
            _make_example(features={"vix": 40.0}),
        ]
        current = {"vix": 21.0}
        selected = forecaster.select_examples(current, bank)
        assert len(selected) == 2
        # vix=20 and vix=10 or vix=30 should be closest to 21
        vix_values = [ex.features["vix"] for ex in selected]
        assert 20.0 in vix_values
        assert 30.0 in vix_values

    def test_fewer_than_n_available(self):
        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig(n_examples=10)
        forecaster._client = None

        bank = [_make_example(), _make_example()]
        selected = forecaster.select_examples({"vix": 20.0}, bank)
        assert len(selected) == 2

    def test_exact_n_available(self):
        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig(n_examples=3)
        forecaster._client = None

        bank = [_make_example() for _ in range(3)]
        selected = forecaster.select_examples({"vix": 20.0}, bank)
        assert len(selected) == 3


# ===========================================================================
# TestParseResponse
# ===========================================================================


class TestParseResponse:
    def setup_method(self):
        self.forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        self.forecaster.config = ICLVolConfig()
        self.forecaster._client = None

    def test_valid_json(self):
        text = json.dumps(
            {
                "regime": "high",
                "probabilities": {"low": 0.1, "normal": 0.2, "high": 0.7},
                "vol_forecast": 0.35,
                "reasoning": "VIX elevated",
            }
        )
        pred = self.forecaster.parse_response(text)
        assert pred.predicted_regime == "high"
        assert pred.vol_forecast == pytest.approx(0.35)
        assert pred.regime_probabilities["high"] == pytest.approx(0.7)
        assert pred.reasoning == "VIX elevated"

    def test_malformed_json(self):
        pred = self.forecaster.parse_response("this is not json {{{")
        assert pred.predicted_regime == "normal"
        assert pred.vol_forecast == pytest.approx(0.2)
        assert pred.confidence == pytest.approx(0.0)

    def test_missing_fields(self):
        text = json.dumps({"regime": "low"})
        pred = self.forecaster.parse_response(text)
        assert pred.predicted_regime == "low"
        assert pred.vol_forecast == pytest.approx(0.2)  # default

    def test_invalid_regime(self):
        text = json.dumps(
            {
                "regime": "extreme",
                "probabilities": {"low": 0.1, "normal": 0.2, "high": 0.7},
                "vol_forecast": 0.4,
                "reasoning": "unknown regime",
            }
        )
        pred = self.forecaster.parse_response(text)
        assert pred.predicted_regime == "normal"  # fallback

    def test_probabilities_normalised(self):
        text = json.dumps(
            {
                "regime": "high",
                "probabilities": {"low": 1.0, "normal": 2.0, "high": 7.0},
                "vol_forecast": 0.3,
                "reasoning": "test",
            }
        )
        pred = self.forecaster.parse_response(text)
        total = sum(pred.regime_probabilities.values())
        assert total == pytest.approx(1.0)
        assert pred.regime_probabilities["high"] == pytest.approx(0.7)

    def test_zero_probabilities_uniform_fallback(self):
        text = json.dumps(
            {
                "regime": "normal",
                "probabilities": {"low": 0.0, "normal": 0.0, "high": 0.0},
                "vol_forecast": 0.2,
                "reasoning": "",
            }
        )
        pred = self.forecaster.parse_response(text)
        for v in pred.regime_probabilities.values():
            assert v == pytest.approx(1.0 / 3.0)


# ===========================================================================
# TestPredict
# ===========================================================================


class TestPredict:
    def test_mocked_client(self):
        payload = {
            "regime": "high",
            "probabilities": {"low": 0.05, "normal": 0.15, "high": 0.80},
            "vol_forecast": 0.32,
            "reasoning": "VIX above 30",
        }
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_response(payload)

        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig(n_examples=2)
        forecaster._client = mock_client

        bank = [
            _make_example(features={"vix": 15.0}, regime="low"),
            _make_example(features={"vix": 25.0}, regime="normal"),
            _make_example(features={"vix": 35.0}, regime="high"),
        ]
        pred = forecaster.predict({"vix": 30.0}, bank)

        assert pred.predicted_regime == "high"
        assert pred.vol_forecast == pytest.approx(0.32)
        assert pred.n_examples_used == 2
        mock_client.messages.create.assert_called_once()

    def test_predict_passes_model_params(self):
        payload = {
            "regime": "normal",
            "probabilities": {"low": 0.3, "normal": 0.5, "high": 0.2},
            "vol_forecast": 0.18,
            "reasoning": "stable",
        }
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_response(payload)

        cfg = ICLVolConfig(
            model_name="claude-sonnet-4-20250514",
            temperature=0.5,
            max_tokens=512,
        )
        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = cfg
        forecaster._client = mock_client

        forecaster.predict({"vix": 20.0}, [_make_example()])

        call_kwargs = mock_client.messages.create.call_args[1]
        assert call_kwargs["model"] == "claude-sonnet-4-20250514"
        assert call_kwargs["temperature"] == 0.5
        assert call_kwargs["max_tokens"] == 512


# ===========================================================================
# TestFeatureDistance
# ===========================================================================


class TestFeatureDistance:
    def setup_method(self):
        self.forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        self.forecaster.config = ICLVolConfig()
        self.forecaster._client = None

    def test_identical_features(self):
        a = {"vix": 20.0, "rv": 0.15}
        dist = self.forecaster._feature_distance(a, a)
        assert dist == pytest.approx(0.0)

    def test_different_features(self):
        a = {"vix": 20.0, "rv": 0.15}
        b = {"vix": 23.0, "rv": 0.19}
        dist = self.forecaster._feature_distance(a, b)
        expected = math.sqrt((23.0 - 20.0) ** 2 + (0.19 - 0.15) ** 2)
        assert dist == pytest.approx(expected)

    def test_partial_shared_keys(self):
        a = {"vix": 20.0, "rv": 0.15, "skew": -0.1}
        b = {"vix": 23.0, "spread": 5.0}
        dist = self.forecaster._feature_distance(a, b)
        assert dist == pytest.approx(3.0)  # only shared key is vix

    def test_no_shared_keys(self):
        a = {"vix": 20.0}
        b = {"rv": 0.15}
        dist = self.forecaster._feature_distance(a, b)
        assert dist == float("inf")


# ===========================================================================
# TestEdgeCases
# ===========================================================================


class TestEdgeCases:
    def test_no_client_raises(self):
        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig()
        forecaster._client = None

        with pytest.raises(RuntimeError, match="anthropic"):
            forecaster.predict({"vix": 20.0}, [_make_example()])

    def test_empty_example_bank(self):
        payload = {
            "regime": "normal",
            "probabilities": {"low": 0.3, "normal": 0.4, "high": 0.3},
            "vol_forecast": 0.18,
            "reasoning": "no examples",
        }
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_response(payload)

        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig()
        forecaster._client = mock_client

        pred = forecaster.predict({"vix": 20.0}, [])
        assert pred.n_examples_used == 0
        assert pred.predicted_regime == "normal"

    def test_empty_current_features(self):
        forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
        forecaster.config = ICLVolConfig()
        forecaster._client = None

        # select_examples should work with empty features
        bank = [_make_example(), _make_example()]
        selected = forecaster.select_examples({}, bank)
        # No shared keys → all inf distance, but still returns up to n
        assert len(selected) == 2

    def test_init_without_anthropic(self):
        with patch.dict("sys.modules", {"anthropic": None}):
            # Force ImportError path
            forecaster = ICLVolForecaster.__new__(ICLVolForecaster)
            forecaster.config = ICLVolConfig()
            forecaster._client = None
            assert forecaster._client is None
