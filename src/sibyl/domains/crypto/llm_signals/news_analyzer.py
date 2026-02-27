"""Claude-powered batch news headline analysis.

Takes a list of headlines (from CryptoCompare or other sources) and uses
Claude to produce structured sentiment analysis:

- ``sentiment_score`` — directional sentiment in ``[-1, 1]``
- ``confidence`` — Claude's confidence in the signal ``[0, 1]``
- ``key_events`` — list of significant event descriptions

Uses ``claude-haiku-4-5-20251001`` for cost efficiency (~$0.004/call at
~500 tokens in, ~200 out).  Falls back to keyword scoring if the API is
unavailable or budget is exhausted.

The ``anthropic`` package is an optional dependency.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

try:
    import anthropic

    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False

# Keyword fallback dictionaries (from existing news_sentiment.py)
_BULLISH = frozenset({
    "surge", "rally", "soar", "bullish", "breakout", "gain",
    "recovery", "uptick", "moon", "pump", "approval", "adopt",
    "etf", "institutional", "partnership", "record", "ath",
})
_BEARISH = frozenset({
    "crash", "plunge", "dump", "bearish", "sell-off", "selloff",
    "hack", "exploit", "fraud", "ban", "regulatory", "sec",
    "lawsuit", "investigation", "fine", "penalty", "collapse",
    "insolvency", "bankrupt", "default", "vulnerability",
})


@dataclass(frozen=True)
class NewsAnalysis:
    """Structured output from headline analysis."""

    sentiment_score: float = 0.0   # -1 (bearish) to 1 (bullish)
    confidence: float = 0.0        # 0 to 1
    key_events: list[str] = field(default_factory=list)
    n_headlines: int = 0
    used_llm: bool = False

    @property
    def is_default(self) -> bool:
        return self.n_headlines == 0


@dataclass
class NewsAnalyzerConfig:
    """Configuration for :class:`ClaudeNewsAnalyzer`."""

    api_key: str = ""
    model: str = "claude-haiku-4-5-20251001"
    max_tokens: int = 300
    temperature: float = 0.0
    max_headlines: int = 20
    enabled: bool = True


class ClaudeNewsAnalyzer:
    """Analyze crypto news headlines using Claude.

    Falls back to keyword-based scoring when Claude is unavailable.

    Parameters
    ----------
    config : NewsAnalyzerConfig | None
        API key, model, and limits.
    """

    def __init__(self, config: NewsAnalyzerConfig | None = None) -> None:
        self._config = config or NewsAnalyzerConfig()
        self._use_llm = (
            self._config.enabled
            and _HAS_ANTHROPIC
            and bool(self._config.api_key)
        )
        self._client = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=self._config.api_key)

    def analyze(self, headlines: list[str], asset: str = "BTC") -> NewsAnalysis:
        """Analyze a batch of headlines.

        Parameters
        ----------
        headlines : list[str]
            Recent news headlines.
        asset : str
            Target asset (for context in the prompt).

        Returns
        -------
        NewsAnalysis
            Structured sentiment analysis.
        """
        if not headlines:
            return NewsAnalysis()

        trimmed = headlines[: self._config.max_headlines]

        if self._use_llm and self._client is not None:
            try:
                return self._analyze_llm(trimmed, asset)
            except Exception:
                logger.warning(
                    "Claude news analysis failed, falling back to keywords",
                    exc_info=True,
                )

        return self._analyze_keywords(trimmed)

    @property
    def estimated_cost_usd(self) -> float:
        """Estimated cost per analyze() call."""
        return 0.004  # ~500 tokens in, ~200 out at Haiku pricing

    # -- LLM analysis -----------------------------------------------------

    def _analyze_llm(self, headlines: list[str], asset: str) -> NewsAnalysis:
        """Structured analysis via Claude."""
        headlines_text = "\n".join(f"- {h}" for h in headlines)

        prompt = (
            f"You are a crypto market analyst. Analyze these {asset} news headlines "
            f"and provide structured sentiment analysis.\n\n"
            f"Headlines:\n{headlines_text}\n\n"
            f"Respond with ONLY valid JSON (no markdown, no code fences):\n"
            f'{{"sentiment_score": <float -1 to 1, -1=very bearish, 1=very bullish>, '
            f'"confidence": <float 0 to 1, how confident you are>, '
            f'"key_events": [<list of 0-3 significant event descriptions>]}}'
        )

        response = self._client.messages.create(  # type: ignore[union-attr]
            model=self._config.model,
            max_tokens=self._config.max_tokens,
            temperature=self._config.temperature,
            messages=[{"role": "user", "content": prompt}],
        )

        text = response.content[0].text.strip()
        # Handle potential markdown code fences
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        data = json.loads(text)

        return NewsAnalysis(
            sentiment_score=max(-1.0, min(1.0, float(data.get("sentiment_score", 0.0)))),
            confidence=max(0.0, min(1.0, float(data.get("confidence", 0.0)))),
            key_events=list(data.get("key_events", []))[:3],
            n_headlines=len(headlines),
            used_llm=True,
        )

    # -- Keyword fallback -------------------------------------------------

    def _analyze_keywords(self, headlines: list[str]) -> NewsAnalysis:
        """Simple keyword-based sentiment scoring."""
        bullish = 0
        bearish = 0
        events: list[str] = []

        for h in headlines:
            words = set(h.lower().split())
            b = len(words & _BULLISH)
            e = len(words & _BEARISH)
            bullish += b
            bearish += e
            if b + e >= 2:
                events.append(h[:80])

        total = bullish + bearish
        if total == 0:
            score = 0.0
            confidence = 0.1
        else:
            score = (bullish - bearish) / total
            confidence = min(total / 10.0, 0.6)  # keyword scoring caps at 0.6

        return NewsAnalysis(
            sentiment_score=max(-1.0, min(1.0, score)),
            confidence=max(0.0, min(1.0, confidence)),
            key_events=events[:3],
            n_headlines=len(headlines),
            used_llm=False,
        )
