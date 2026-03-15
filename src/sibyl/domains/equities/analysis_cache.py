"""Parquet-backed cache for Claude equity analyses.

Re-analyze only after new filing or quarterly.  Much cheaper than re-running
Claude on every prediction cycle.

Layout::

    {cache_dir}/{TICKER}.parquet   — one row per ticker, all signal fields

Uses :mod:`pyarrow` / :mod:`pandas` for I/O (both are already Sibyl deps).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from sibyl.domains.equities.analysis_prompts import PROMPT_VERSION

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Signal dataclass
# ---------------------------------------------------------------------------

CATALYST_TYPES = frozenset(
    {
        "product_launch",
        "M_and_A",
        "restructuring",
        "regulatory",
        "earnings",
        "other",
    }
)


@dataclass(frozen=True)
class EquityAnalysis:
    """Structured output from Claude equity analysis.

    All-neutral defaults allow safe degradation when the LLM is unavailable.
    """

    # Filing signals (0-1)
    management_quality: float = 0.5
    moat_durability: float = 0.5
    revenue_quality: float = 0.5
    growth_trajectory: float = 0.5
    risk_severity: float = 0.5
    accounting_red_flags: float = 0.3
    forward_guidance_confidence: float = 0.5

    # News signals
    competitive_position_delta: float = 0.0  # -1 to 1
    catalyst_present: bool = False
    catalyst_type: str = "other"
    sector_tailwind: float = 0.5  # 0-1
    valuation_attractiveness: float = 0.5  # 0-1

    # Composite
    overall_conviction: float = 0.5  # 0-1
    reasoning: str = ""

    # Metadata
    analyzed_at: str = ""
    prompt_version: str = PROMPT_VERSION
    used_llm: bool = False

    @property
    def is_default(self) -> bool:
        """True when this is an uncached neutral placeholder."""
        return self.analyzed_at == "" and not self.used_llm


# ---------------------------------------------------------------------------
# Cache config
# ---------------------------------------------------------------------------


@dataclass
class EquityAnalysisCacheConfig:
    """Configuration for :class:`EquityAnalysisCache`."""

    cache_dir: str = "data/equities/analyses"
    ttl_days: int = 90
    max_daily_cost_usd: float = 50.0


# ---------------------------------------------------------------------------
# Cache implementation
# ---------------------------------------------------------------------------

# Columns stored in parquet — must match EquityAnalysis field names exactly.
_SIGNAL_COLUMNS = [
    "management_quality",
    "moat_durability",
    "revenue_quality",
    "growth_trajectory",
    "risk_severity",
    "accounting_red_flags",
    "forward_guidance_confidence",
    "competitive_position_delta",
    "catalyst_present",
    "catalyst_type",
    "sector_tailwind",
    "valuation_attractiveness",
    "overall_conviction",
    "reasoning",
    "analyzed_at",
    "prompt_version",
    "used_llm",
]


class EquityAnalysisCache:
    """Parquet-backed per-ticker cache for :class:`EquityAnalysis`.

    Parameters
    ----------
    config : EquityAnalysisCacheConfig | None
        Cache directory, TTL, and cost budget.
    """

    def __init__(self, config: EquityAnalysisCacheConfig | None = None) -> None:
        self._config = config or EquityAnalysisCacheConfig()
        self._cache_dir = Path(self._config.cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)

        # Daily cost tracking — uses UTC date for reset so the budget
        # survives process restarts within the same calendar day.
        self._daily_cost_usd: float = 0.0
        self._cost_reset_date: str = datetime.now(UTC).strftime("%Y-%m-%d")

    # -- Public API ---------------------------------------------------------

    def get(self, ticker: str) -> EquityAnalysis | None:
        """Return cached analysis, or ``None`` if expired / missing."""
        path = self._parquet_path(ticker)
        if not path.exists():
            return None

        try:
            df = pd.read_parquet(path)
        except Exception:
            logger.warning("Failed to read cache for %s", ticker, exc_info=True)
            return None

        if df.empty:
            return None

        row = df.iloc[0]
        analysis = self._row_to_analysis(row)

        if self._is_expired(analysis):
            return None

        return analysis

    def set(self, ticker: str, analysis: EquityAnalysis) -> None:
        """Persist analysis to parquet (one row per ticker, overwrites)."""
        data = {col: [getattr(analysis, col)] for col in _SIGNAL_COLUMNS}
        df = pd.DataFrame(data)
        path = self._parquet_path(ticker)
        try:
            df.to_parquet(path, index=False)
        except Exception:
            logger.warning("Failed to write cache for %s", ticker, exc_info=True)

    def is_stale(self, ticker: str) -> bool:
        """True if the cached analysis is older than ``ttl_days`` or missing."""
        path = self._parquet_path(ticker)
        if not path.exists():
            return True

        try:
            df = pd.read_parquet(path, columns=["analyzed_at"])
        except Exception:
            return True

        if df.empty:
            return True

        analyzed_at_str = str(df.iloc[0]["analyzed_at"])
        if not analyzed_at_str:
            return True

        try:
            analyzed_at = datetime.fromisoformat(analyzed_at_str)
            age_days = (datetime.now(UTC) - analyzed_at).days
            return age_days >= self._config.ttl_days
        except (ValueError, TypeError):
            return True

    def list_cached(self) -> list[str]:
        """Return tickers with cached analyses (regardless of staleness)."""
        return sorted(p.stem.upper() for p in self._cache_dir.glob("*.parquet"))

    def _maybe_reset_daily_budget(self) -> None:
        """Reset daily cost if the UTC date has rolled over."""
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        if today != self._cost_reset_date:
            self._daily_cost_usd = 0.0
            self._cost_reset_date = today

    def would_exceed_budget(self, cost_usd: float) -> bool:
        """Check whether adding *cost_usd* would exceed the daily budget."""
        self._maybe_reset_daily_budget()
        return (self._daily_cost_usd + cost_usd) > self._config.max_daily_cost_usd

    def record_cost(self, cost_usd: float) -> bool:
        """Record API cost.  Returns ``False`` if daily budget exceeded."""
        self._maybe_reset_daily_budget()

        self._daily_cost_usd += cost_usd
        if self._daily_cost_usd > self._config.max_daily_cost_usd:
            logger.warning(
                "Equity analyst daily cost limit reached ($%.2f / $%.2f)",
                self._daily_cost_usd,
                self._config.max_daily_cost_usd,
            )
            return False
        return True

    @property
    def daily_cost_usd(self) -> float:
        return self._daily_cost_usd

    # -- Internals ----------------------------------------------------------

    def _parquet_path(self, ticker: str) -> Path:
        """Path to the parquet cache file for a given ticker."""
        return self._cache_dir / f"{ticker.upper()}.parquet"

    def _is_expired(self, analysis: EquityAnalysis) -> bool:
        """Check if an analysis has exceeded the TTL."""
        if not analysis.analyzed_at:
            return True
        try:
            analyzed_at = datetime.fromisoformat(analysis.analyzed_at)
            age_days = (datetime.now(UTC) - analyzed_at).days
            return age_days >= self._config.ttl_days
        except (ValueError, TypeError):
            return True

    @staticmethod
    def _row_to_analysis(row: pd.Series) -> EquityAnalysis:
        """Convert a DataFrame row to an EquityAnalysis instance."""
        return EquityAnalysis(
            management_quality=float(row.get("management_quality", 0.5)),
            moat_durability=float(row.get("moat_durability", 0.5)),
            revenue_quality=float(row.get("revenue_quality", 0.5)),
            growth_trajectory=float(row.get("growth_trajectory", 0.5)),
            risk_severity=float(row.get("risk_severity", 0.5)),
            accounting_red_flags=float(row.get("accounting_red_flags", 0.3)),
            forward_guidance_confidence=float(row.get("forward_guidance_confidence", 0.5)),
            competitive_position_delta=float(row.get("competitive_position_delta", 0.0)),
            catalyst_present=bool(row.get("catalyst_present", False)),
            catalyst_type=str(row.get("catalyst_type", "other")),
            sector_tailwind=float(row.get("sector_tailwind", 0.5)),
            valuation_attractiveness=float(row.get("valuation_attractiveness", 0.5)),
            overall_conviction=float(row.get("overall_conviction", 0.5)),
            reasoning=str(row.get("reasoning", "")),
            analyzed_at=str(row.get("analyzed_at", "")),
            prompt_version=str(row.get("prompt_version", PROMPT_VERSION)),
            used_llm=bool(row.get("used_llm", False)),
        )
