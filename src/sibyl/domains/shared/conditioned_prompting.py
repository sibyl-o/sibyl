"""Market-conditioned LLM prompting for prediction market contracts.

Conditions LLM prompts on current market state (price, volume, spread,
regime) to produce probability estimates grounded in observable market
microstructure.  The market context anchors the LLM's reasoning and
reduces hallucination by providing concrete numerical reference points.

The approach follows the "context-augmented generation" paradigm
(Lewis et al. 2020, RAG) but substitutes retrieved documents with
real-time market state, which is more appropriate for prediction
markets where timeliness dominates over textual breadth.

Usage:
    prompter = MarketConditionedPrompter()
    state = MarketState(price=65.0, volume=12000.0, spread=2.0)
    prediction = prompter.predict("Will BTC exceed 70k by Friday?", state)
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ConditionedPromptConfig:
    """Configuration for market-conditioned prompting."""

    model_name: str = "claude-haiku-4-5-20251001"
    temperature: float = 0.3
    max_tokens: int = 512
    market_context_fields: tuple[str, ...] = ("price", "volume", "spread", "regime")
    confidence_threshold: float = 0.6


@dataclass(frozen=True)
class MarketState:
    """Current market microstructure snapshot.

    Attributes:
        price: Current price in cents (1-99 implied probability).
        volume: 24-hour trading volume.
        spread: Bid-ask spread in cents.
        regime: Market regime label (e.g. "normal", "volatile", "trending").
        additional: Extra numeric context fields.
    """

    price: float
    volume: float
    spread: float
    regime: str = "normal"
    additional: dict[str, float] = field(default_factory=dict)


@dataclass
class ConditionedPrediction:
    """Prediction result from conditioned prompting.

    Attributes:
        probability: Estimated event probability (0-1).
        confidence: Model confidence in the estimate (0-1).
        reasoning: Free-text reasoning from the LLM.
        market_context_used: Which market state fields were included.
        raw_response: Raw LLM response text.
    """

    probability: float
    confidence: float
    reasoning: str
    market_context_used: list[str]
    raw_response: str


class MarketConditionedPrompter:
    """Condition LLM prompts on real-time market state for prediction markets.

    Builds structured prompts that embed current market microstructure
    (price, volume, spread, regime) alongside the contract question,
    then parses the LLM response into a calibrated probability estimate.

    The market context serves as an informational anchor — the LLM sees
    what the market currently implies and can agree, disagree, or
    express uncertainty relative to the crowd price.

    Reference: Lewis et al. 2020 "Retrieval-Augmented Generation for
    Knowledge-Intensive NLP Tasks" (adapted for real-time market state).
    """

    def __init__(self, config: ConditionedPromptConfig | None = None) -> None:
        self.config = config or ConditionedPromptConfig()
        self._client: Any = None
        try:
            from sibyl import claude_cli as anthropic

            self._client = anthropic.Anthropic()
        except ImportError:
            pass

    def predict(self, contract_title: str, market_state: MarketState) -> ConditionedPrediction:
        """Generate a market-conditioned prediction for a contract.

        Args:
            contract_title: The prediction market contract question.
            market_state: Current market microstructure snapshot.

        Returns:
            Parsed prediction with probability, confidence, and reasoning.

        Raises:
            RuntimeError: If the anthropic package is not installed.
        """
        if self._client is None:
            raise RuntimeError(
                "anthropic package required for MarketConditionedPrompter. "
                "Install with: pip install anthropic"
            )

        prompt = self.build_prompt(contract_title, market_state)
        logger.info(
            "conditioned_prompt_request",
            contract=contract_title,
            model=self.config.model_name,
        )

        response = self._client.messages.create(
            model=self.config.model_name,
            max_tokens=self.config.max_tokens,
            temperature=self.config.temperature,
            messages=[{"role": "user", "content": prompt}],
        )

        text_blocks = [b for b in response.content if hasattr(b, "text")]
        raw_text = text_blocks[0].text  # type: ignore[union-attr]
        prediction = self.parse_response(raw_text)
        prediction.raw_response = raw_text
        prediction.market_context_used = list(self.config.market_context_fields)

        logger.info(
            "conditioned_prompt_result",
            contract=contract_title,
            probability=prediction.probability,
            confidence=prediction.confidence,
        )

        return prediction

    def build_prompt(self, contract_title: str, market_state: MarketState) -> str:
        """Build a structured prompt with embedded market context.

        Args:
            contract_title: The prediction market contract question.
            market_state: Current market microstructure snapshot.

        Returns:
            Formatted prompt string for the LLM.
        """
        context = self.format_market_context(market_state)

        prompt = (
            "You are a prediction market analyst. Given the contract and "
            "current market state below, estimate the probability of the "
            "event occurring.\n\n"
            f"Contract: {contract_title}\n\n"
            f"Current Market State:\n{context}\n\n"
            "Respond with a JSON object containing exactly these fields:\n"
            '- "probability": a float between 0 and 1\n'
            '- "confidence": a float between 0 and 1 indicating your '
            "confidence in the estimate\n"
            '- "reasoning": a brief explanation of your reasoning\n\n'
            "Respond ONLY with valid JSON, no other text."
        )

        return prompt

    def parse_response(self, response_text: str) -> ConditionedPrediction:
        """Parse LLM response text into a structured prediction.

        Attempts JSON parsing first, falls back to default values
        (probability=0.5, confidence=0.0) on malformed responses.

        Args:
            response_text: Raw text from the LLM.

        Returns:
            Parsed prediction result.
        """
        try:
            data = json.loads(response_text)
            probability = float(data.get("probability", 0.5))
            confidence = float(data.get("confidence", 0.0))
            reasoning = str(data.get("reasoning", ""))

            # Clamp to valid ranges
            probability = max(0.0, min(1.0, probability))
            confidence = max(0.0, min(1.0, confidence))

            return ConditionedPrediction(
                probability=probability,
                confidence=confidence,
                reasoning=reasoning,
                market_context_used=[],
                raw_response=response_text,
            )
        except (json.JSONDecodeError, TypeError, ValueError):
            logger.warning(
                "conditioned_prompt_parse_failure",
                response_preview=response_text[:200],
            )
            return ConditionedPrediction(
                probability=0.5,
                confidence=0.0,
                reasoning="Failed to parse LLM response",
                market_context_used=[],
                raw_response=response_text,
            )

    def format_market_context(self, market_state: MarketState) -> str:
        """Format market state into a human-readable context string.

        Args:
            market_state: Current market microstructure snapshot.

        Returns:
            Multi-line string summarizing market state.
        """
        lines: list[str] = []
        fields = self.config.market_context_fields

        if "price" in fields:
            lines.append(
                f"- Price: {market_state.price:.1f} cents "
                f"({market_state.price:.1f}% implied probability)"
            )
        if "volume" in fields:
            lines.append(f"- 24h Volume: {market_state.volume:,.0f} contracts")
        if "spread" in fields:
            lines.append(f"- Bid-Ask Spread: {market_state.spread:.1f} cents")
        if "regime" in fields:
            lines.append(f"- Market Regime: {market_state.regime}")

        # Include any additional fields
        for key, value in market_state.additional.items():
            lines.append(f"- {key}: {value:.4f}")

        return "\n".join(lines)

    def batch_predict(
        self, contracts: list[tuple[str, MarketState]]
    ) -> list[ConditionedPrediction]:
        """Generate predictions for multiple contracts sequentially.

        Args:
            contracts: List of (contract_title, market_state) pairs.

        Returns:
            List of predictions in the same order as input.
        """
        results: list[ConditionedPrediction] = []
        for title, state in contracts:
            prediction = self.predict(title, state)
            results.append(prediction)
        return results
