"""In-context learning for volatility regime forecasting.

Provides historical regime examples in an LLM prompt so the model can
predict the current regime and produce a forward vol forecast.  The
approach leverages the few-shot generalisation ability of large language
models: given *N* labelled (features -> regime, realised vol) examples
the LLM infers the mapping and applies it to the current market state.

Reference:
    Brown, T. et al. (2020). "Language Models are Few-Shot Learners."
    NeurIPS 33, 1877-1901.

Usage:
    from sibyl.learning.icl_vol_forecast import ICLVolForecaster, ICLVolConfig

    forecaster = ICLVolForecaster(ICLVolConfig(n_examples=5))
    prediction = forecaster.predict(current_features, example_bank)
    # prediction.predicted_regime   — "low" / "normal" / "high"
    # prediction.vol_forecast       — annualised vol estimate
    # prediction.regime_probabilities — per-regime softmax dict

The ``anthropic`` package is an optional dependency.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ICLVolConfig:
    """Configuration for in-context learning vol regime forecasting."""

    n_examples: int = 5
    model_name: str = "claude-haiku-4-5-20251001"
    temperature: float = 0.2
    max_tokens: int = 256
    regime_labels: tuple[str, ...] = ("low", "normal", "high")
    vol_lookback: int = 21


# ---------------------------------------------------------------------------
# Example & result dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VolRegimeExample:
    """A single labelled example of market features → regime + vol."""

    features: dict[str, float]
    realized_vol: float
    regime: str
    description: str


@dataclass
class ICLVolPrediction:
    """Mutable result of an ICL vol regime prediction."""

    predicted_regime: str
    regime_probabilities: dict[str, float]
    vol_forecast: float
    confidence: float
    reasoning: str
    n_examples_used: int


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------


class ICLVolForecaster:
    """In-context learning forecaster for volatility regimes.

    Selects the most similar historical examples from an example bank,
    builds a structured few-shot prompt, calls the Anthropic API, and
    parses the JSON response into an ``ICLVolPrediction``.
    """

    def __init__(self, config: ICLVolConfig | None = None) -> None:
        self.config = config or ICLVolConfig()
        self._client: Any = None
        try:
            from sibyl import claude_cli as anthropic

            self._client = anthropic.Anthropic()
        except ImportError:
            pass

    # -- Public API ---------------------------------------------------------

    def predict(
        self,
        current_features: dict[str, float],
        example_bank: list[VolRegimeExample],
    ) -> ICLVolPrediction:
        """Predict the current vol regime using in-context learning.

        Args:
            current_features: Market features at the current time.
            example_bank: Pool of labelled historical examples.

        Returns:
            ``ICLVolPrediction`` with regime, probabilities, and vol forecast.

        Raises:
            RuntimeError: If the ``anthropic`` package is not installed.
        """
        if self._client is None:
            raise RuntimeError(
                "anthropic package is required for ICLVolForecaster — "
                "install with: pip install anthropic"
            )

        examples = self.select_examples(current_features, example_bank)
        prompt = self.build_prompt(current_features, examples)

        logger.debug(
            "icl_vol_forecast.predict",
            n_examples=len(examples),
            n_features=len(current_features),
        )

        response = self._client.messages.create(
            model=self.config.model_name,
            max_tokens=self.config.max_tokens,
            temperature=self.config.temperature,
            messages=[{"role": "user", "content": prompt}],
        )

        text_blocks = [b for b in response.content if hasattr(b, "text")]
        response_text = text_blocks[0].text if text_blocks else ""
        prediction = self.parse_response(response_text)
        prediction.n_examples_used = len(examples)
        return prediction

    def build_prompt(
        self,
        current_features: dict[str, float],
        examples: list[VolRegimeExample],
    ) -> str:
        """Build a structured ICL prompt with examples and current state.

        The prompt asks the LLM to return a JSON object with keys:
        ``regime``, ``probabilities``, ``vol_forecast``, ``reasoning``.
        """
        regime_str = ", ".join(self.config.regime_labels)

        lines: list[str] = [
            "You are a quantitative volatility analyst.  Given historical "
            "examples of market features mapped to volatility regimes and "
            "realised vol, predict the current regime and forward vol.\n",
            f"Valid regimes: {regime_str}\n",
            "--- HISTORICAL EXAMPLES ---\n",
        ]

        for i, ex in enumerate(examples, 1):
            feat_str = json.dumps(ex.features, indent=None)
            lines.append(
                f"Example {i}:\n"
                f"  Features: {feat_str}\n"
                f"  Realised Vol: {ex.realized_vol:.4f}\n"
                f"  Regime: {ex.regime}\n"
                f"  Context: {ex.description}\n"
            )

        current_str = json.dumps(current_features, indent=None)
        lines.append("--- CURRENT STATE ---\n")
        lines.append(f"Features: {current_str}\n")
        lines.append(
            "Respond with ONLY a JSON object (no markdown) containing:\n"
            '  "regime": one of [' + regime_str + "]\n"
            '  "probabilities": {regime: probability} summing to 1.0\n'
            '  "vol_forecast": annualised vol estimate (float)\n'
            '  "reasoning": brief explanation\n'
        )
        return "\n".join(lines)

    def select_examples(
        self,
        current_features: dict[str, float],
        example_bank: list[VolRegimeExample],
    ) -> list[VolRegimeExample]:
        """Select the N most similar examples by feature distance.

        Uses Euclidean distance on shared feature keys.  If the bank has
        fewer than ``n_examples`` entries, all are returned.
        """
        n = self.config.n_examples
        if len(example_bank) <= n:
            return list(example_bank)

        scored = [
            (self._feature_distance(current_features, ex.features), ex) for ex in example_bank
        ]
        scored.sort(key=lambda t: t[0])
        return [ex for _, ex in scored[:n]]

    def parse_response(self, response_text: str) -> ICLVolPrediction:
        """Parse the LLM JSON response into an ``ICLVolPrediction``.

        Falls back to safe defaults if the response is malformed or
        missing required fields.
        """
        try:
            data = json.loads(response_text)
        except (json.JSONDecodeError, TypeError):
            logger.warning("icl_vol_forecast.parse_failed", raw=response_text[:200])
            return self._fallback_prediction()

        regime = data.get("regime", "normal")
        if regime not in self.config.regime_labels:
            logger.warning(
                "icl_vol_forecast.invalid_regime",
                regime=regime,
                valid=self.config.regime_labels,
            )
            regime = "normal"

        raw_probs = data.get("probabilities", {})
        probabilities: dict[str, float] = {}
        for label in self.config.regime_labels:
            probabilities[label] = float(raw_probs.get(label, 0.0))
        prob_sum = sum(probabilities.values())
        if prob_sum > 0:
            probabilities = {k: v / prob_sum for k, v in probabilities.items()}
        else:
            # uniform fallback
            n_labels = len(self.config.regime_labels)
            probabilities = {k: 1.0 / n_labels for k in self.config.regime_labels}

        vol_forecast = float(data.get("vol_forecast", 0.2))
        reasoning = str(data.get("reasoning", ""))

        confidence = probabilities.get(regime, 0.0)

        return ICLVolPrediction(
            predicted_regime=regime,
            regime_probabilities=probabilities,
            vol_forecast=vol_forecast,
            confidence=confidence,
            reasoning=reasoning,
            n_examples_used=0,
        )

    # -- Internal -----------------------------------------------------------

    def _feature_distance(self, a: dict[str, float], b: dict[str, float]) -> float:
        """Euclidean distance on shared feature keys."""
        shared = set(a.keys()) & set(b.keys())
        if not shared:
            return float("inf")
        return math.sqrt(sum((a[k] - b[k]) ** 2 for k in shared))

    def _fallback_prediction(self) -> ICLVolPrediction:
        """Return a safe default prediction when parsing fails."""
        n_labels = len(self.config.regime_labels)
        return ICLVolPrediction(
            predicted_regime="normal",
            regime_probabilities={k: 1.0 / n_labels for k in self.config.regime_labels},
            vol_forecast=0.2,
            confidence=0.0,
            reasoning="",
            n_examples_used=0,
        )
