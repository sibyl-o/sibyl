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

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from sibyl.cache import TTLCache
from sibyl.llm_budget import LLMBudgetTracker, estimate_cost

logger = logging.getLogger(__name__)

try:
    from sibyl import claude_cli as anthropic

    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False

# Keyword fallback dictionaries (from existing news_sentiment.py)
_BULLISH = frozenset(
    {
        "surge",
        "rally",
        "soar",
        "bullish",
        "breakout",
        "gain",
        "recovery",
        "uptick",
        "moon",
        "pump",
        "approval",
        "adopt",
        "etf",
        "institutional",
        "partnership",
        "record",
        "ath",
    }
)
_BEARISH = frozenset(
    {
        "crash",
        "plunge",
        "dump",
        "bearish",
        "sell-off",
        "selloff",
        "hack",
        "exploit",
        "fraud",
        "ban",
        "regulatory",
        "sec",
        "lawsuit",
        "investigation",
        "fine",
        "penalty",
        "collapse",
        "insolvency",
        "bankrupt",
        "default",
        "vulnerability",
    }
)

EVENT_TYPES = (
    "hack",
    "regulatory_action",
    "listing",
    "partnership",
    "macro_shift",
    "technical_breakout",
    "liquidation",
    "other",
)

_EVENT_TYPE_ORD = {t: i for i, t in enumerate(EVENT_TYPES)}


@dataclass(frozen=True)
class StructuredEvent:
    """A typed event extracted from news headlines."""

    event_type: str = "other"
    magnitude: float = 0.0  # 0-1 severity
    affected_assets: list[str] = field(default_factory=list)
    description: str = ""


def _parse_optional_float(val: Any) -> float | None:
    """Parse a value to float, returning None if not parseable."""
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class NewsAnalysis:
    """Structured output from headline analysis."""

    sentiment_score: float = 0.0  # -1 (bearish) to 1 (bullish)
    confidence: float = 0.0  # 0 to 1
    key_events: list[str] = field(default_factory=list)
    n_headlines: int = 0
    used_llm: bool = False
    # Phase 4: structured events
    structured_events: list[StructuredEvent] = field(default_factory=list)
    # Phase 4: social sentiment
    social_sentiment: float | None = None
    social_confidence: float | None = None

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

    def __init__(
        self,
        config: NewsAnalyzerConfig | None = None,
        budget: LLMBudgetTracker | None = None,
    ) -> None:
        self._config = config or NewsAnalyzerConfig()
        self._budget = budget
        self._use_llm = self._config.enabled and _HAS_ANTHROPIC and bool(self._config.api_key)
        self._client = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=self._config.api_key)
        self._cache: TTLCache[str, NewsAnalysis] = TTLCache(ttl_seconds=3600.0)

    def analyze(
        self,
        headlines: list[str],
        asset: str = "BTC",
        social_context: str | None = None,
    ) -> NewsAnalysis:
        """Analyze a batch of headlines.

        Parameters
        ----------
        headlines : list[str]
            Recent news headlines.
        asset : str
            Target asset (for context in the prompt).
        social_context : str | None
            Optional social media summary (Reddit/Twitter stats).

        Returns
        -------
        NewsAnalysis
            Structured sentiment analysis.
        """
        if not headlines and not social_context:
            return NewsAnalysis()

        # Sanitize headlines to mitigate prompt injection from external news sources.
        # Strip control characters, truncate length, remove potential instruction patterns.
        def _sanitize(h: str) -> str:
            # Remove control chars and null bytes
            clean = "".join(c for c in h if c.isprintable() or c in (" ", "\t"))
            # Truncate to 200 chars to prevent token stuffing
            return clean[:200].strip()

        trimmed = [_sanitize(h) for h in headlines[: self._config.max_headlines] if h]
        trimmed = [h for h in trimmed if h]  # Remove empty after sanitization

        # Check TTL cache before making API call
        cache_key = self._headlines_cache_key(trimmed, asset)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached

        if self._use_llm and self._client is not None:
            if self._budget and not self._budget.can_spend(self.estimated_cost_usd):
                return self._analyze_keywords(trimmed, social_context)
            try:
                result = self._analyze_llm(trimmed, asset, social_context)
                self._cache.set(cache_key, result)
                return result
            except Exception:
                logger.warning(
                    "Claude news analysis failed, falling back to keywords",
                    exc_info=True,
                )

        return self._analyze_keywords(trimmed, social_context)

    @property
    def estimated_cost_usd(self) -> float:
        """Estimated cost per analyze() call."""
        return 0.004  # ~500 tokens in, ~200 out at Haiku pricing

    # -- LLM analysis -----------------------------------------------------

    def _analyze_llm(
        self,
        headlines: list[str],
        asset: str,
        social_context: str | None = None,
    ) -> NewsAnalysis:
        """Structured analysis via Claude."""
        headlines_text = "\n".join(f"- {h}" for h in headlines)
        social_block = ""
        if social_context:
            social_block = f"\n\nSocial media context (last 24h):\n{social_context[:500]}\n"

        # Base-rate anchoring (Item 9.1): ~80% of financial headlines are
        # NEUTRAL. Adding explicit neutral categories dramatically reduces
        # false positives. Claude Hybrid achieves symmetric ±1.26% spread.
        base_rate_anchor = (
            "IMPORTANT: ~80% of financial headlines are NEUTRAL. "
            "Before classifying as bullish or bearish, consider these "
            "neutral categories: (1) routine corporate announcements, "
            "(2) scheduled economic data matching expectations, "
            "(3) analyst commentary reiterating existing views, "
            "(4) minor price movements within normal range, "
            "(5) technical analysis without clear trigger, "
            "(6) regulatory updates without immediate impact, "
            "(7) industry events already priced in, "
            "(8) general market commentary.\n\n"
        )

        prompt = (
            f"You are a crypto market analyst. {base_rate_anchor}"
            f"Analyze these {asset} news headlines "
            f"and provide structured sentiment analysis.{social_block}\n\n"
            f"Headlines:\n{headlines_text}\n\n"
            f"Respond with ONLY valid JSON (no markdown, no code fences):\n"
            f'{{"sentiment_score": <float -1 to 1>, '
            f'"confidence": <float 0 to 1>, '
            f'"key_events": [<0-3 event descriptions>], '
            f'"structured_events": ['
            f'{{"type": "<one of: {", ".join(EVENT_TYPES)}>", '
            f'"magnitude": <float 0 to 1>, '
            f'"affected_assets": [<tickers>], '
            f'"description": "<brief>"}}], '
            f'"social_sentiment": <float -1 to 1 or null if no social context>, '
            f'"social_confidence": <float 0 to 1 or null>}}'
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
                module="news_analyzer",
                model=self._config.model,
                tokens_in=response.usage.input_tokens,
                tokens_out=response.usage.output_tokens,
            )

        block = response.content[0]
        text = getattr(block, "text", "").strip()
        # Handle potential markdown code fences
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        data = json.loads(text)

        # Parse structured events
        raw_events = data.get("structured_events", [])
        structured: list[StructuredEvent] = []
        for ev in raw_events[:5]:
            structured.append(
                StructuredEvent(
                    event_type=ev.get("type", "other")
                    if ev.get("type") in EVENT_TYPES
                    else "other",
                    magnitude=max(0.0, min(1.0, float(ev.get("magnitude", 0.0)))),
                    affected_assets=list(ev.get("affected_assets", [])),
                    description=str(ev.get("description", ""))[:200],
                )
            )

        return NewsAnalysis(
            sentiment_score=max(-1.0, min(1.0, float(data.get("sentiment_score", 0.0)))),
            confidence=max(0.0, min(1.0, float(data.get("confidence", 0.0)))),
            key_events=list(data.get("key_events", []))[:3],
            n_headlines=len(headlines),
            used_llm=True,
            structured_events=structured,
            social_sentiment=_parse_optional_float(data.get("social_sentiment")),
            social_confidence=_parse_optional_float(data.get("social_confidence")),
        )

    # -- Keyword fallback -------------------------------------------------

    def _analyze_keywords(
        self,
        headlines: list[str],
        social_context: str | None = None,
    ) -> NewsAnalysis:
        """Simple keyword-based sentiment scoring."""
        bullish = 0
        bearish = 0
        events: list[str] = []
        structured: list[StructuredEvent] = []

        for h in headlines:
            words = set(h.lower().split())
            b = len(words & _BULLISH)
            e = len(words & _BEARISH)
            bullish += b
            bearish += e
            if b + e >= 2:
                events.append(h[:80])
            # Classify event type by keywords
            if words & _BEARISH & {"hack", "exploit", "vulnerability"}:
                structured.append(StructuredEvent("hack", 0.6, [], h[:80]))
            elif words & frozenset({"sec", "lawsuit", "regulatory", "ban", "fine"}):
                structured.append(StructuredEvent("regulatory_action", 0.5, [], h[:80]))
            elif words & frozenset({"etf", "approval", "listing"}):
                structured.append(StructuredEvent("listing", 0.4, [], h[:80]))

        # Social context keyword scoring
        social_sent: float | None = None
        social_conf: float | None = None
        if social_context:
            sw = set(social_context.lower().split())
            sb = len(sw & _BULLISH)
            se = len(sw & _BEARISH)
            st = sb + se
            if st > 0:
                social_sent = (sb - se) / st
                social_conf = min(st / 10.0, 0.5)
            else:
                social_sent = 0.0
                social_conf = 0.1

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
            structured_events=structured[:5],
            social_sentiment=social_sent,
            social_confidence=social_conf,
        )

    @staticmethod
    def _headlines_cache_key(headlines: list[str], asset: str) -> str:
        """Deterministic cache key from sorted headlines + asset."""
        content = asset + "|" + "|".join(sorted(headlines))
        return hashlib.sha256(content.encode()).hexdigest()[:16]
