"""Claude-powered equity research analyst.

Analyzes SEC filings + news to produce structured investment signals.
Falls back to heuristic scoring when Claude API unavailable.

Cost: ~200 stocks x ~$0.15/analysis = ~$30/batch.  Monthly ~ $30.

The ``anthropic`` package is an optional dependency.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime

from sibyl.domains.equities.analysis_cache import (
    CATALYST_TYPES,
    EquityAnalysis,
    EquityAnalysisCache,
    EquityAnalysisCacheConfig,
)
from sibyl.domains.equities.analysis_prompts import (
    DEFAULT_ANALYSIS_PROMPTS,
    PROMPT_VERSION,
    AnalysisPrompts,
)
from sibyl.llm.self_consistency import SelfConsistencyConfig, run_self_consistency
from sibyl.llm_budget import LLMBudgetTracker, estimate_cost

logger = logging.getLogger(__name__)

try:
    from sibyl import claude_cli as anthropic

    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False

# ---------------------------------------------------------------------------
# Keyword dictionaries for heuristic fallback
# ---------------------------------------------------------------------------

_MOAT_KEYWORDS = frozenset(
    {
        "competitive advantage",
        "switching costs",
        "network effect",
        "network effects",
        "economies of scale",
        "barrier to entry",
        "barriers to entry",
        "brand loyalty",
        "patent",
        "patents",
        "proprietary",
        "intangible",
        "pricing power",
        "cost advantage",
        "efficient scale",
        "toll bridge",
        "dominant",
        "market leader",
    }
)

_RISK_KEYWORDS = frozenset(
    {
        "litigation",
        "lawsuit",
        "regulatory",
        "investigation",
        "subpoena",
        "material weakness",
        "going concern",
        "default",
        "covenant",
        "impairment",
        "restructuring",
        "downgrade",
        "concentration risk",
        "cybersecurity",
        "data breach",
        "product recall",
        "class action",
        "sec inquiry",
    }
)

_GROWTH_KEYWORDS = frozenset(
    {
        "revenue growth",
        "expanding",
        "new market",
        "new product",
        "strong demand",
        "backlog",
        "pipeline",
        "tam",
        "total addressable",
        "accelerating",
        "outperform",
        "beat",
        "exceeded expectations",
        "raised guidance",
        "upgraded",
        "momentum",
    }
)

_DECLINE_KEYWORDS = frozenset(
    {
        "revenue decline",
        "declining",
        "headwind",
        "contraction",
        "missed",
        "below expectations",
        "lowered guidance",
        "downgraded",
        "market share loss",
        "customer churn",
        "pricing pressure",
    }
)

_CATALYST_KEYWORDS = {
    "product_launch": frozenset(
        {
            "launch",
            "release",
            "new product",
            "fda approval",
            "rollout",
            "unveil",
            "introduce",
        }
    ),
    "M_and_A": frozenset(
        {
            "acquisition",
            "merger",
            "acquire",
            "takeover",
            "buyout",
            "deal",
            "transaction",
        }
    ),
    "restructuring": frozenset(
        {
            "restructuring",
            "layoff",
            "cost cutting",
            "spinoff",
            "spin-off",
            "divestiture",
            "reorganization",
        }
    ),
    "regulatory": frozenset(
        {
            "regulatory",
            "regulation",
            "compliance",
            "antitrust",
            "fda",
            "sec",
            "ftc",
            "doj",
        }
    ),
    "earnings": frozenset(
        {
            "earnings",
            "quarterly results",
            "guidance",
            "outlook",
            "profit",
            "revenue surprise",
        }
    ),
}

_RECURRING_KEYWORDS = frozenset(
    {
        "subscription",
        "recurring",
        "saas",
        "arr",
        "mrr",
        "contract revenue",
        "recurring revenue",
        "retention rate",
        "net dollar retention",
        "nrr",
    }
)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class ClaudeEquityAnalystConfig:
    """Configuration for :class:`ClaudeEquityAnalyst`."""

    api_key: str = ""
    model: str = "claude-haiku-4-5-20251001"
    max_tokens: int = 1000
    temperature: float = 0.0
    enabled: bool = True
    cache_config: EquityAnalysisCacheConfig | None = None


# ---------------------------------------------------------------------------
# Analyst
# ---------------------------------------------------------------------------


class ClaudeEquityAnalyst:
    """Analyze SEC filings + news using Claude to produce investment signals.

    Falls back to keyword/ratio heuristics when Claude API is unavailable.

    Parameters
    ----------
    config : ClaudeEquityAnalystConfig | None
        API key, model, and limits.
    """

    def __init__(
        self,
        config: ClaudeEquityAnalystConfig | None = None,
        budget: LLMBudgetTracker | None = None,
        prompts: AnalysisPrompts | None = None,
        consistency: SelfConsistencyConfig | None = None,
    ) -> None:
        self._config = config or ClaudeEquityAnalystConfig()
        self._budget = budget
        # Injectable prompt bundle; defaults to the production module constants.
        self._prompts = prompts or DEFAULT_ANALYSIS_PROMPTS
        # Advisory self-consistency guard — dark unless SIBYL_LLM_CONSISTENCY_K>1.
        self._consistency = consistency or SelfConsistencyConfig.from_env()

        # Resolve API key from config or environment
        api_key = self._config.api_key or os.environ.get("ANTHROPIC_API_KEY", "")

        self._use_llm = self._config.enabled and _HAS_ANTHROPIC and bool(api_key)
        self._client = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=api_key)

        self._cache = EquityAnalysisCache(self._config.cache_config)

    # -- Public API ---------------------------------------------------------

    def analyze_stock(
        self,
        ticker: str,
        filing_text: str = "",
        news_text: str = "",
        fundamentals: dict | None = None,
        company_name: str = "",
    ) -> EquityAnalysis:
        """Produce an :class:`EquityAnalysis` for a single stock.

        1. Check cache -- return if fresh.
        2. If LLM available: run :meth:`_analyze_with_claude`.
        3. Else: run :meth:`_analyze_heuristic` (keyword fallback).
        4. Cache result and return.

        Parameters
        ----------
        ticker : str
            Stock ticker (e.g. ``"AAPL"``).
        filing_text : str
            Excerpt from 10-K or 10-Q (MD&A, risk factors, etc.).
        news_text : str
            Recent news headlines/summaries concatenated.
        fundamentals : dict | None
            Key ratios (``revenue_growth``, ``recurring_pct``, ``pe_ratio``,
            ``debt_to_equity``, etc.).
        company_name : str
            Human-readable company name (for prompt context).
        """
        # 1. Cache check
        cached = self._cache.get(ticker)
        if cached is not None:
            logger.debug("Cache hit for %s (analyzed_at=%s)", ticker, cached.analyzed_at)
            return cached

        # 2. Analyze
        if self._use_llm and self._client is not None:
            if self._budget and not self._budget.can_spend(self.estimated_cost_usd):
                logger.warning("LLM budget exhausted, heuristic fallback for %s", ticker)
                analysis = self._analyze_heuristic(ticker, filing_text, news_text, fundamentals)
            elif self._cache.would_exceed_budget(self.estimated_cost_usd):
                logger.warning(
                    "Daily cost budget exceeded, falling back to heuristic for %s",
                    ticker,
                )
                analysis = self._analyze_heuristic(ticker, filing_text, news_text, fundamentals)
            else:
                analysis = self._analyze_with_claude(
                    ticker, filing_text, news_text, fundamentals, company_name
                )
                # Record cost AFTER successful LLM call (not before) so budget
                # is not drained when the API call throws an exception.
                if analysis.used_llm:
                    self._cache.record_cost(self.estimated_cost_usd)
        else:
            analysis = self._analyze_heuristic(ticker, filing_text, news_text, fundamentals)

        # 4. Cache and return
        self._cache.set(ticker, analysis)
        return analysis

    def analyze_batch(
        self,
        stocks: list[dict],
    ) -> dict[str, EquityAnalysis]:
        """Batch analysis for a stock universe.

        Skips tickers that are cached and fresh.

        Parameters
        ----------
        stocks : list[dict]
            Each dict has keys: ``ticker``, ``filing_text``, ``news_text``,
            ``fundamentals``, ``company_name``.

        Returns
        -------
        dict[str, EquityAnalysis]
            Mapping of ticker to analysis result.
        """
        results: dict[str, EquityAnalysis] = {}
        for stock in stocks:
            ticker = stock.get("ticker", "")
            if not ticker:
                continue
            results[ticker] = self.analyze_stock(
                ticker=ticker,
                filing_text=stock.get("filing_text", ""),
                news_text=stock.get("news_text", ""),
                fundamentals=stock.get("fundamentals"),
                company_name=stock.get("company_name", ""),
            )
        return results

    @property
    def estimated_cost_usd(self) -> float:
        """Estimated cost per full analysis (~2K tokens in, ~800 out)."""
        return 0.15

    @property
    def cache(self) -> EquityAnalysisCache:
        """Access the underlying analysis cache."""
        return self._cache

    # -- LLM analysis -------------------------------------------------------

    def _analyze_with_claude(
        self,
        ticker: str,
        filing_text: str,
        news_text: str,
        fundamentals: dict | None,
        company_name: str,
    ) -> EquityAnalysis:
        """Run composite prompt through Claude and parse structured output.

        Falls back to :meth:`_analyze_heuristic` on any exception.
        """
        try:
            return self._run_claude_analysis(
                ticker, filing_text, news_text, fundamentals, company_name
            )
        except Exception:
            logger.warning(
                "Claude analysis failed for %s, falling back to heuristic",
                ticker,
                exc_info=True,
            )
            return self._analyze_heuristic(ticker, filing_text, news_text, fundamentals)

    def _run_claude_analysis(
        self,
        ticker: str,
        filing_text: str,
        news_text: str,
        fundamentals: dict | None,
        company_name: str,
    ) -> EquityAnalysis:
        """Execute the multi-step Claude analysis pipeline."""
        assert self._client is not None

        filing_type = "10-K/10-Q"
        fundamentals_summary = json.dumps(fundamentals or {}, indent=2)

        # Step 1: Analyze filing (if text provided)
        if filing_text:
            filing_prompt = self._prompts.filing_prompt.format(
                ticker=ticker,
                company_name=company_name or ticker,
                filing_type=filing_type,
                filing_text=filing_text[:8000],  # Truncate for token budget
            )
            filing_json = self._call_claude(filing_prompt)
        else:
            filing_json = "{}"

        # Step 2: Analyze news (if text provided)
        if news_text:
            news_prompt = self._prompts.news_prompt.format(
                ticker=ticker,
                company_name=company_name or ticker,
                news_text=news_text[:4000],
            )
            news_json = self._call_claude(news_prompt)
        else:
            news_json = "{}"

        # Step 3: Composite analysis
        composite_prompt = self._prompts.composite_prompt.format(
            ticker=ticker,
            filing_analysis_json=filing_json,
            news_analysis_json=news_json,
            fundamentals_summary=fundamentals_summary[:2000],
        )
        composite_text = self._call_claude(composite_prompt)
        try:
            data = json.loads(composite_text)
        except json.JSONDecodeError:
            logger.warning("Failed to parse LLM JSON response for %s", ticker)
            raise

        now = datetime.now(UTC).isoformat()

        result = EquityAnalysis(
            management_quality=_clamp01(data.get("management_quality", 0.5)),
            moat_durability=_clamp01(data.get("moat_durability", 0.5)),
            revenue_quality=_clamp01(data.get("revenue_quality", 0.5)),
            growth_trajectory=_clamp01(data.get("growth_trajectory", 0.5)),
            risk_severity=_clamp01(data.get("risk_severity", 0.5)),
            accounting_red_flags=_clamp01(data.get("accounting_red_flags", 0.3)),
            forward_guidance_confidence=_clamp01(data.get("forward_guidance_confidence", 0.5)),
            competitive_position_delta=max(
                -1.0, min(1.0, float(data.get("competitive_position_delta", 0.0)))
            ),
            catalyst_present=bool(data.get("catalyst_present", False)),
            catalyst_type=(
                data.get("catalyst_type", "other")
                if data.get("catalyst_type") in CATALYST_TYPES
                else "other"
            ),
            sector_tailwind=_clamp01(data.get("sector_tailwind", 0.5)),
            valuation_attractiveness=_clamp01(data.get("valuation_attractiveness", 0.5)),
            overall_conviction=_clamp01(data.get("overall_conviction", 0.5)),
            reasoning=str(data.get("reasoning", ""))[:500],
            analyzed_at=now,
            prompt_version=PROMPT_VERSION,
            used_llm=True,
        )

        # Advisory self-consistency: re-score only the composite step (holding the
        # filing/news analyses fixed) at elevated temperature and log how stable
        # overall_conviction is. Never changes `result`; dark unless enabled.
        if self._consistency.enabled:

            def _resample(temperature: float) -> float | None:
                raw = self._call_claude(composite_prompt, temperature=temperature)
                try:
                    sampled = json.loads(raw)
                except json.JSONDecodeError:
                    return None
                return _clamp01(sampled.get("overall_conviction", 0.5))

            run_self_consistency(
                result.overall_conviction,
                _resample,
                config=self._consistency,
                label=f"equities:{ticker}",
                low_confidence_std=0.15,
            )

        return result

    def _call_claude(self, prompt: str, *, temperature: float | None = None) -> str:
        """Send a prompt to Claude and return the raw text response.

        ``temperature`` overrides the configured temperature for a single call
        (used by the self-consistency guard to re-sample at elevated temperature).
        """
        assert self._client is not None

        response = self._client.messages.create(
            model=self._config.model,
            max_tokens=self._config.max_tokens,
            temperature=(temperature if temperature is not None else self._config.temperature),
            system=self._prompts.system,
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
                module="equity_analyst",
                model=self._config.model,
                tokens_in=response.usage.input_tokens,
                tokens_out=response.usage.output_tokens,
            )

        block = response.content[0]
        text = getattr(block, "text", "").strip()

        # Handle potential markdown code fences
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        return text

    # -- Heuristic fallback --------------------------------------------------

    def _analyze_heuristic(
        self,
        ticker: str,
        filing_text: str,
        news_text: str,
        fundamentals: dict | None,
    ) -> EquityAnalysis:
        """Simple keyword/ratio-based scoring as fallback.

        Produces reasonable neutral-biased signals without LLM calls.
        """
        combined = f"{filing_text} {news_text}".lower()
        fundamentals = fundamentals or {}

        # Management quality: neutral default (no keywords to reliably score)
        management_quality = 0.5

        # Moat durability: keyword presence
        moat_hits = sum(1 for kw in _MOAT_KEYWORDS if kw in combined)
        moat_durability = _clamp01(0.3 + moat_hits * 0.08)

        # Revenue quality: check fundamentals for recurring revenue
        recurring_pct = fundamentals.get("recurring_pct", 0.0)
        recurring_hits = sum(1 for kw in _RECURRING_KEYWORDS if kw in combined)
        revenue_quality = _clamp01(0.3 + float(recurring_pct) * 0.005 + recurring_hits * 0.06)

        # Growth trajectory: fundamentals revenue_growth + keyword signals
        revenue_growth = fundamentals.get("revenue_growth", 0.0)
        growth_hits = sum(1 for kw in _GROWTH_KEYWORDS if kw in combined)
        decline_hits = sum(1 for kw in _DECLINE_KEYWORDS if kw in combined)
        growth_trajectory = _clamp01(
            0.5 + float(revenue_growth) * 0.5 + (growth_hits - decline_hits) * 0.05
        )

        # Risk severity: count risk keywords
        risk_hits = sum(1 for kw in _RISK_KEYWORDS if kw in combined)
        risk_severity = _clamp01(0.2 + risk_hits * 0.06)

        # Accounting red flags: conservative default
        accounting_red_flags = 0.3

        # Forward guidance confidence: neutral default
        forward_guidance_confidence = 0.5

        # Competitive position delta: growth vs decline keyword balance
        competitive_position_delta = max(-1.0, min(1.0, (growth_hits - decline_hits) * 0.1))

        # Catalyst detection
        catalyst_present = False
        catalyst_type = "other"
        for cat_type, keywords in _CATALYST_KEYWORDS.items():
            hits = sum(1 for kw in keywords if kw in combined)
            if hits >= 2:
                catalyst_present = True
                catalyst_type = cat_type
                break

        # Sector tailwind: neutral default
        sector_tailwind = 0.5

        # Valuation attractiveness: use P/E if available
        pe_ratio = fundamentals.get("pe_ratio")
        if pe_ratio is not None:
            try:
                pe = float(pe_ratio)
                if pe <= 0:
                    valuation_attractiveness = 0.3  # Negative earnings
                elif pe < 15:
                    valuation_attractiveness = 0.75
                elif pe < 25:
                    valuation_attractiveness = 0.5
                elif pe < 40:
                    valuation_attractiveness = 0.35
                else:
                    valuation_attractiveness = 0.2
            except (TypeError, ValueError):
                valuation_attractiveness = 0.5
        else:
            valuation_attractiveness = 0.5

        # Overall conviction: weighted average of signals
        scores = [
            management_quality,
            moat_durability,
            revenue_quality,
            growth_trajectory,
            1.0 - risk_severity,  # Invert: low risk -> high conviction
            1.0 - accounting_red_flags,
            forward_guidance_confidence,
            sector_tailwind,
            valuation_attractiveness,
        ]
        overall_conviction = _clamp01(sum(scores) / len(scores))

        now = datetime.now(UTC).isoformat()

        return EquityAnalysis(
            management_quality=management_quality,
            moat_durability=moat_durability,
            revenue_quality=revenue_quality,
            growth_trajectory=growth_trajectory,
            risk_severity=risk_severity,
            accounting_red_flags=accounting_red_flags,
            forward_guidance_confidence=forward_guidance_confidence,
            competitive_position_delta=competitive_position_delta,
            catalyst_present=catalyst_present,
            catalyst_type=catalyst_type,
            sector_tailwind=sector_tailwind,
            valuation_attractiveness=valuation_attractiveness,
            overall_conviction=overall_conviction,
            reasoning=f"Heuristic analysis for {ticker} based on keyword scoring.",
            analyzed_at=now,
            prompt_version=PROMPT_VERSION,
            used_llm=False,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _clamp01(value: float) -> float:
    """Clamp a float to [0.0, 1.0]."""
    return max(0.0, min(1.0, float(value)))
