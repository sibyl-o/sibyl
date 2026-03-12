"""Narrative regime detection from news events.

Classifies the current market narrative into one of four regimes:
    - **risk_on**: positive momentum, ETF approvals, institutional adoption
    - **risk_off**: market fear, liquidations, macro headwinds
    - **regulatory_fear**: SEC actions, bans, enforcement
    - **neutral**: no strong narrative signal

Designed to work with ``ClaudeNewsAnalyzer`` output.  Can also be used
independently with keyword-based classification when LLM is unavailable.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sibyl.domains.crypto.llm_signals.news_analyzer import NewsAnalysis

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NarrativeRegime:
    """Regime classification output."""

    risk_on: float = 0.0
    risk_off: float = 0.0
    regulatory_fear: float = 0.0
    neutral: float = 0.0
    dominant: str = "neutral"

    @property
    def is_default(self) -> bool:
        return (
            self.risk_on == 0.0
            and self.risk_off == 0.0
            and self.regulatory_fear == 0.0
            and self.neutral == 0.0
        )


# Keywords that indicate specific regimes
_RISK_ON_KEYWORDS = frozenset(
    {
        "etf",
        "approval",
        "institutional",
        "adoption",
        "partnership",
        "record",
        "ath",
        "rally",
        "surge",
        "breakthrough",
        "upgrade",
        "bullish",
        "momentum",
        "inflow",
        "accumulation",
    }
)

_RISK_OFF_KEYWORDS = frozenset(
    {
        "crash",
        "liquidation",
        "sell-off",
        "selloff",
        "fear",
        "panic",
        "outflow",
        "dump",
        "collapse",
        "recession",
        "downturn",
        "contagion",
        "insolvency",
        "bankrupt",
    }
)

_REGULATORY_KEYWORDS = frozenset(
    {
        "sec",
        "regulatory",
        "ban",
        "lawsuit",
        "enforcement",
        "fine",
        "penalty",
        "investigation",
        "compliance",
        "subpoena",
        "crackdown",
        "sanctions",
        "cftc",
        "doj",
    }
)


class NarrativeRegimeDetector:
    """Classify market narrative regime from news analysis.

    Parameters
    ----------
    risk_on_threshold : float
        Minimum sentiment score to classify as risk-on.
    risk_off_threshold : float
        Maximum sentiment score to classify as risk-off.
    regulatory_boost : float
        Weight boost for regulatory keyword matches.
    """

    def __init__(
        self,
        risk_on_threshold: float = 0.3,
        risk_off_threshold: float = -0.3,
        regulatory_boost: float = 1.5,
    ) -> None:
        self._risk_on_threshold = risk_on_threshold
        self._risk_off_threshold = risk_off_threshold
        self._regulatory_boost = regulatory_boost

    def classify(self, analysis: NewsAnalysis) -> NarrativeRegime:
        """Classify the narrative regime from a news analysis.

        Uses both the LLM sentiment score (if available) and keyword
        matching on event descriptions to determine the regime.
        """
        if analysis.is_default:
            return NarrativeRegime(neutral=1.0, dominant="neutral")

        # Score each regime based on sentiment + events
        scores = {
            "risk_on": 0.0,
            "risk_off": 0.0,
            "regulatory_fear": 0.0,
            "neutral": 0.2,  # baseline
        }

        # Sentiment-based scoring
        if analysis.sentiment_score > self._risk_on_threshold:
            scores["risk_on"] += analysis.sentiment_score * analysis.confidence
        elif analysis.sentiment_score < self._risk_off_threshold:
            scores["risk_off"] += abs(analysis.sentiment_score) * analysis.confidence

        # Event keyword scoring
        for event in analysis.key_events:
            words = set(event.lower().split())
            if words & _REGULATORY_KEYWORDS:
                scores["regulatory_fear"] += self._regulatory_boost
            if words & _RISK_ON_KEYWORDS:
                scores["risk_on"] += 0.5
            if words & _RISK_OFF_KEYWORDS:
                scores["risk_off"] += 0.5

        # Normalize to probabilities
        total = sum(scores.values())
        if total <= 0:
            return NarrativeRegime(neutral=1.0, dominant="neutral")

        risk_on = scores["risk_on"] / total
        risk_off = scores["risk_off"] / total
        regulatory = scores["regulatory_fear"] / total
        neutral = scores["neutral"] / total

        # Determine dominant regime
        dominant_score = max(scores.values())
        dominant = "neutral"
        for k, v in scores.items():
            if v == dominant_score:
                dominant = k
                break

        return NarrativeRegime(
            risk_on=round(risk_on, 4),
            risk_off=round(risk_off, 4),
            regulatory_fear=round(regulatory, 4),
            neutral=round(neutral, 4),
            dominant=dominant,
        )
