"""Post-settlement trade reviewer using Claude.

Subscribes to the SettlementBus and reviews each settled trade
to identify what the model got right/wrong and what information
was available at entry that could have predicted the outcome.

Logs structured insights to parquet for pattern analysis.

The ``anthropic`` package is an optional dependency.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd

from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.llm_budget import LLMBudgetTracker, estimate_cost

logger = logging.getLogger(__name__)

try:
    from sibyl import claude_cli as anthropic

    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False


_REVIEW_PROMPT = (
    "You are a quantitative trading analyst reviewing a settled prediction market trade.\n\n"
    "Trade details:\n"
    "- Contract: {contract_id}\n"
    "- Domain: {domain}\n"
    "- Side: {side}\n"
    "- Predicted probability: {predicted_prob:.1%}\n"
    "- Actual outcome: {outcome}\n"
    "- Realized P&L: ${realized_pnl:.2f}\n"
    "- Settled at: {settled_at}\n"
    "{context_block}"
    "\nAnalyze this trade and respond with ONLY valid JSON (no markdown):\n"
    '{{"verdict": "<correct|incorrect|marginal>",'
    ' "what_model_got_right": "<1-2 sentences>",'
    ' "what_model_missed": "<1-2 sentences>",'
    ' "information_available_at_entry": "<key signals that were available>",'
    ' "feature_suggestions": [<0-3 concrete feature engineering ideas>],'
    ' "confidence_in_review": <float 0-1>}}'
)


@dataclass(frozen=True)
class TradeReview:
    """Structured output from trade review."""

    contract_id: str
    domain: str
    verdict: str = "marginal"
    what_model_got_right: str = ""
    what_model_missed: str = ""
    information_available_at_entry: str = ""
    feature_suggestions: list[str] = field(default_factory=list)
    confidence_in_review: float = 0.0
    used_llm: bool = False
    reviewed_at: str = ""


@dataclass
class TradeReviewerConfig:
    """Configuration for the trade reviewer."""

    api_key: str = ""
    model: str = "claude-haiku-4-5-20251001"
    max_tokens: int = 400
    temperature: float = 0.0
    enabled: bool = True
    log_dir: str = "data/trade_reviews"
    max_daily_cost_usd: float = 0.25
    min_pnl_cents_to_review: int = 100  # Only review trades with |PnL| > $1


class ClaudeTradeReviewer:
    """Post-settlement trade reviewer using Claude.

    Implements SettlementSubscriber protocol — subscribe to SettlementBus
    to receive settlement events automatically.

    Parameters
    ----------
    config : TradeReviewerConfig | None
        API key, model, and limits.
    context_fn : callable | None
        Optional function that returns additional context string for a contract_id.
        Signature: (contract_id: str) -> str
    """

    def __init__(
        self,
        config: TradeReviewerConfig | None = None,
        context_fn: object = None,
        budget: LLMBudgetTracker | None = None,
    ) -> None:
        self._config = config or TradeReviewerConfig()
        self._context_fn = context_fn
        self._budget = budget
        api_key = self._config.api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        self._use_llm = self._config.enabled and _HAS_ANTHROPIC and bool(api_key)
        self._client = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=api_key)
        self._log_dir = Path(self._config.log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._daily_cost_usd = 0.0
        self._reviews: list[TradeReview] = []

    def on_settlement(self, event: SettlementEvent) -> None:
        """SettlementSubscriber protocol — called by SettlementBus."""
        if abs(event.realized_pnl_cents) < self._config.min_pnl_cents_to_review:
            return
        review = self.review(event)
        self._reviews.append(review)
        self._save_review(review)

    def review(self, event: SettlementEvent) -> TradeReview:
        """Review a settled trade.

        Parameters
        ----------
        event : SettlementEvent
            Settlement event from the bus.

        Returns
        -------
        TradeReview
            Structured review output.
        """
        if self._budget and not self._budget.can_spend(0.005):
            return self._review_heuristic(event)

        if self._use_llm and self._daily_cost_usd < self._config.max_daily_cost_usd:
            try:
                return self._review_llm(event)
            except Exception:
                logger.warning(
                    "Claude trade review failed for %s, using heuristic",
                    event.contract_id,
                    exc_info=True,
                )
        return self._review_heuristic(event)

    @property
    def review_count(self) -> int:
        return len(self._reviews)

    @property
    def daily_cost_usd(self) -> float:
        return self._daily_cost_usd

    def get_reviews(self, domain: str | None = None) -> list[TradeReview]:
        """Return collected reviews, optionally filtered by domain."""
        if domain is None:
            return list(self._reviews)
        return [r for r in self._reviews if r.domain == domain]

    # -- LLM review -------------------------------------------------------

    def _review_llm(self, event: SettlementEvent) -> TradeReview:
        """Review via Claude."""
        context_block = ""
        if self._context_fn is not None:
            try:
                ctx = self._context_fn(event.contract_id)  # type: ignore[operator]
                if ctx:
                    context_block = f"\nAdditional context:\n{ctx[:500]}\n"
            except Exception:
                # Enriching the prompt with extra context is best-effort — a failing
                # context_fn must not block the review — but log it (don't swallow
                # silently) so a broken callback is diagnosable.
                logger.debug("trade_reviewer context_fn failed", exc_info=True)

        prompt = _REVIEW_PROMPT.format(
            contract_id=event.contract_id,
            domain=event.domain,
            side=event.side,
            # Deliberately side-relative (NOT prob_yes): this renders next to
            # `Side:` in a human/LLM review prompt, where "we bought NO at 69%"
            # is the natural reading. Statistical consumers must use prob_yes.
            predicted_prob=event.predicted_prob,
            outcome="YES (event occurred)" if event.outcome else "NO (event did not occur)",
            realized_pnl=event.realized_pnl_cents / 100.0,
            settled_at=event.settled_at.isoformat(),
            context_block=context_block,
        )

        response = self._client.messages.create(  # type: ignore[union-attr]
            model=self._config.model,
            max_tokens=self._config.max_tokens,
            temperature=self._config.temperature,
            messages=[{"role": "user", "content": prompt}],
        )

        if self._budget and hasattr(response, "usage"):
            cost = estimate_cost(
                self._config.model,
                response.usage.input_tokens,
                response.usage.output_tokens,
            )
            self._budget.record_spend(
                cost,
                module="trade_reviewer",
                model=self._config.model,
                tokens_in=response.usage.input_tokens,
                tokens_out=response.usage.output_tokens,
            )
        self._daily_cost_usd += 0.005  # ~$0.005 per review at Haiku pricing

        text = getattr(response.content[0], "text", "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        data = json.loads(text)

        return TradeReview(
            contract_id=event.contract_id,
            domain=event.domain,
            verdict=data.get("verdict", "marginal"),
            what_model_got_right=str(data.get("what_model_got_right", "")),
            what_model_missed=str(data.get("what_model_missed", "")),
            information_available_at_entry=str(
                data.get("information_available_at_entry", ""),
            ),
            feature_suggestions=list(data.get("feature_suggestions", []))[:3],
            confidence_in_review=max(
                0.0,
                min(1.0, float(data.get("confidence_in_review", 0.5))),
            ),
            used_llm=True,
            reviewed_at=datetime.now().isoformat(),
        )

    # -- Heuristic review --------------------------------------------------

    def _review_heuristic(self, event: SettlementEvent) -> TradeReview:
        """Simple rule-based review."""
        prob = event.predicted_prob
        correct = (prob > 0.5 and event.outcome) or (prob <= 0.5 and not event.outcome)
        confident_wrong = abs(prob - 0.5) > 0.2 and not correct
        marginal = abs(prob - 0.5) < 0.1

        if marginal:
            verdict = "marginal"
        elif correct:
            verdict = "correct"
        else:
            verdict = "incorrect"

        suggestions = []
        if confident_wrong:
            suggestions.append(
                f"Model was {prob:.0%} confident but wrong — investigate domain-specific signals"
            )
        if event.domain == "crypto" and not correct:
            suggestions.append("Check if macro regime shifted near settlement")

        return TradeReview(
            contract_id=event.contract_id,
            domain=event.domain,
            verdict=verdict,
            what_model_got_right="Directional call" if correct else "",
            what_model_missed="" if correct else "Outcome direction",
            feature_suggestions=suggestions,
            confidence_in_review=0.3,
            used_llm=False,
            reviewed_at=datetime.now().isoformat(),
        )

    # -- Persistence -------------------------------------------------------

    def _save_review(self, review: TradeReview) -> None:
        """Append review to domain-specific parquet file."""
        path = self._log_dir / f"reviews_{review.domain}.parquet"
        row = {
            "contract_id": review.contract_id,
            "domain": review.domain,
            "verdict": review.verdict,
            "what_model_got_right": review.what_model_got_right,
            "what_model_missed": review.what_model_missed,
            "feature_suggestions": json.dumps(review.feature_suggestions),
            "confidence_in_review": review.confidence_in_review,
            "used_llm": review.used_llm,
            "reviewed_at": review.reviewed_at,
        }
        new_df = pd.DataFrame([row])

        if path.exists():
            existing = pd.read_parquet(path)
            combined = pd.concat([existing, new_df], ignore_index=True)
        else:
            combined = new_df

        combined.to_parquet(path, index=False)
