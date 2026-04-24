"""Zero-shot LLM predictor for directional stock movement.

Uses structured prompts to elicit directional (up/down/neutral) predictions
from a large language model without any task-specific fine-tuning.  The model
receives market context (price, volume, sector, market cap) and returns a
JSON-structured prediction with direction, confidence, and reasoning.

Academic basis:
    Lopez-Lira & Tang (2023) — "Can ChatGPT Forecast Stock Price Movements?
    Return Predictability and Large Language Models."  Demonstrated that LLM
    zero-shot sentiment classification of financial news headlines produces
    statistically significant next-day return predictability.

Usage::

    predictor = LLMZeroShotPredictor()
    result = predictor.predict("AAPL", {"price": 185.0, "volume": 55_000_000,
                                         "sector": "Technology", "market_cap": 2.9e12})
    print(f"{result.direction} ({result.confidence:.0%}): {result.reasoning}")
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_VALID_DIRECTIONS = frozenset({"up", "down", "neutral"})

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LLMZeroShotConfig:
    """Configuration for :class:`LLMZeroShotPredictor`.

    Attributes
    ----------
    model_name : str
        Anthropic model identifier.
    temperature : float
        Sampling temperature (lower = more deterministic).
    max_tokens : int
        Maximum tokens in the completion.
    market_context_fields : tuple[str, ...]
        Expected fields in the market context dict.
    confidence_threshold : float
        Minimum confidence to treat a prediction as actionable.
    """

    model_name: str = "claude-haiku-4-5-20251001"
    temperature: float = 0.3
    max_tokens: int = 512
    market_context_fields: tuple[str, ...] = ("price", "volume", "sector", "market_cap")
    confidence_threshold: float = 0.6


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass
class LLMZeroShotPrediction:
    """Prediction result from zero-shot LLM analysis.

    Attributes
    ----------
    direction : str
        Predicted direction: ``"up"``, ``"down"``, or ``"neutral"``.
    confidence : float
        Model confidence in [0, 1].
    reasoning : str
        Free-text explanation of the prediction rationale.
    raw_response : str
        Raw text returned by the LLM (before parsing).
    """

    direction: str = "neutral"
    confidence: float = 0.0
    reasoning: str = ""
    raw_response: str = ""


# ---------------------------------------------------------------------------
# Predictor
# ---------------------------------------------------------------------------


_SYSTEM_PROMPT = (
    "You are a quantitative equity analyst. Given market context for a stock, "
    "predict the most likely short-term directional move. Respond ONLY with a "
    'JSON object containing exactly three keys: "direction" (one of "up", '
    '"down", "neutral"), "confidence" (float 0-1), and "reasoning" '
    "(brief explanation). No markdown fences, no extra text."
)


class LLMZeroShotPredictor:
    """Zero-shot stock movement predictor using structured LLM prompts.

    Builds a structured prompt from ticker + market context, sends it to
    an Anthropic model, and parses the JSON response into an
    :class:`LLMZeroShotPrediction`.

    Parameters
    ----------
    config : LLMZeroShotConfig | None
        Predictor configuration.  Defaults are sensible for Haiku.
    """

    def __init__(self, config: LLMZeroShotConfig | None = None) -> None:
        self._config = config or LLMZeroShotConfig()
        self._client: Any = None

        try:
            from sibyl import claude_cli as anthropic  # noqa: F811

            self._client = anthropic.Anthropic()
        except ImportError:
            logger.warning("anthropic package not installed; predict() will raise")

    # -- Public API ---------------------------------------------------------

    def predict(
        self,
        ticker: str,
        market_context: dict[str, Any],
    ) -> LLMZeroShotPrediction:
        """Predict directional movement for a single ticker.

        Parameters
        ----------
        ticker : str
            Stock ticker symbol (e.g. ``"AAPL"``).
        market_context : dict[str, Any]
            Market data keyed by context field names (price, volume, etc.).

        Returns
        -------
        LLMZeroShotPrediction

        Raises
        ------
        RuntimeError
            If the ``anthropic`` package is not installed.
        """
        if self._client is None:
            raise RuntimeError(
                "anthropic package is required for LLMZeroShotPredictor.predict(). "
                "Install with: pip install anthropic"
            )

        prompt = self.build_prompt(ticker, market_context)
        response_text = self._call_llm(prompt)

        prediction = self.parse_response(response_text)
        logger.info(
            "zero_shot_prediction",
            ticker=ticker,
            direction=prediction.direction,
            confidence=prediction.confidence,
        )
        return prediction

    def build_prompt(self, ticker: str, market_context: dict[str, Any]) -> str:
        """Build a structured prediction prompt.

        Parameters
        ----------
        ticker : str
            Stock ticker symbol.
        market_context : dict[str, Any]
            Market data for prompt context.

        Returns
        -------
        str
            The assembled prompt text.
        """
        context_lines: list[str] = []
        for field_name in self._config.market_context_fields:
            value = market_context.get(field_name)
            if value is not None:
                context_lines.append(f"  {field_name}: {value}")

        # Include any extra fields not in the configured set
        extra_fields = set(market_context.keys()) - set(self._config.market_context_fields)
        for field_name in sorted(extra_fields):
            value = market_context[field_name]
            if value is not None:
                context_lines.append(f"  {field_name}: {value}")

        context_block = "\n".join(context_lines) if context_lines else "  (no data available)"

        return (
            f"Analyze the following stock and predict its short-term directional move.\n\n"
            f"Ticker: {ticker}\n"
            f"Market Context:\n{context_block}\n\n"
            f'Respond with a JSON object containing "direction" (up/down/neutral), '
            f'"confidence" (0-1 float), and "reasoning" (brief explanation).'
        )

    def parse_response(self, response_text: str) -> LLMZeroShotPrediction:
        """Parse an LLM response into a structured prediction.

        Handles malformed JSON gracefully by returning a neutral prediction
        with zero confidence.

        Parameters
        ----------
        response_text : str
            Raw text from the LLM.

        Returns
        -------
        LLMZeroShotPrediction
        """
        cleaned = response_text.strip()

        # Strip markdown code fences if present
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        try:
            data = json.loads(cleaned)
        except (json.JSONDecodeError, ValueError):
            logger.warning("malformed_llm_response", raw=response_text[:200])
            return LLMZeroShotPrediction(
                direction="neutral",
                confidence=0.0,
                reasoning="Failed to parse LLM response",
                raw_response=response_text,
            )

        direction = str(data.get("direction", "neutral")).lower()
        if direction not in _VALID_DIRECTIONS:
            direction = "neutral"

        try:
            confidence = float(data.get("confidence", 0.0))
            confidence = max(0.0, min(1.0, confidence))
        except (TypeError, ValueError):
            confidence = 0.0

        reasoning = str(data.get("reasoning", ""))

        return LLMZeroShotPrediction(
            direction=direction,
            confidence=confidence,
            reasoning=reasoning,
            raw_response=response_text,
        )

    def batch_predict(
        self,
        tickers: list[str],
        market_contexts: dict[str, dict],
    ) -> dict[str, LLMZeroShotPrediction]:
        """Predict directional movement for multiple tickers.

        Parameters
        ----------
        tickers : list[str]
            List of ticker symbols.
        market_contexts : dict[str, dict]
            Mapping of ticker to its market context dict.

        Returns
        -------
        dict[str, LLMZeroShotPrediction]
            Mapping of ticker to prediction result.
        """
        results: dict[str, LLMZeroShotPrediction] = {}
        for ticker in tickers:
            ctx = market_contexts.get(ticker, {})
            try:
                results[ticker] = self.predict(ticker, ctx)
            except Exception:
                logger.error("batch_predict_failed", ticker=ticker, exc_info=True)
                results[ticker] = LLMZeroShotPrediction(
                    direction="neutral",
                    confidence=0.0,
                    reasoning=f"Prediction failed for {ticker}",
                    raw_response="",
                )
        return results

    # -- Internal -----------------------------------------------------------

    def _call_llm(self, prompt: str) -> str:
        """Send prompt to Anthropic and return raw text response."""
        assert self._client is not None

        response = self._client.messages.create(
            model=self._config.model_name,
            max_tokens=self._config.max_tokens,
            temperature=self._config.temperature,
            system=_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )

        block = response.content[0]
        return getattr(block, "text", "").strip()
