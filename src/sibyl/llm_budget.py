"""Centralized LLM API budget tracking for Sibyl.

All 9 Claude-calling modules check this tracker before making API calls.
Three-layer budget defense (any layer tripping causes heuristic fallback):

1. **total_budget_usd** — lifetime hard ceiling ($25 default = your Anthropic
   credits). Raise this as trading profits come in, Kelly-style.
2. **monthly_limit_usd** — pace control ($20 default). Prevents burning the
   total budget in one aggressive month.
3. **daily_limit_usd** — burst protection ($1 default). Prevents a runaway
   batch job from eating a week of budget in one day.

Persists spend data to a JSON file so budgets survive process restarts.
Daily/monthly windows use calendar dates (UTC), not monotonic timers.

Usage::

    from sibyl.llm_budget import LLMBudgetTracker, LLMBudgetConfig

    budget = LLMBudgetTracker(LLMBudgetConfig(total_budget_usd=25.00))

    if budget.can_spend(0.004):
        response = client.messages.create(...)
        cost = compute_cost(response.usage)
        budget.record_spend(cost, module="news_analyzer", model="haiku",
                            tokens_in=500, tokens_out=200)
    else:
        return fallback_result()

To increase budget after profitable trades::

    # In TOML config — just raise the number
    [llm_budget]
    total_budget_usd = 50.00   # was 25, doubled after first profitable month
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pricing table (per 1M tokens)
# ---------------------------------------------------------------------------

MODEL_PRICING: dict[str, dict[str, float]] = {
    "claude-haiku-4-5-20251001": {"input": 0.80, "output": 1.00, "cache_read": 0.08},
    "claude-sonnet-4-5-20250929": {"input": 3.00, "output": 15.00, "cache_read": 0.30},
}

# Fallback for unknown models — use Haiku pricing as conservative estimate
_DEFAULT_PRICING = {"input": 0.80, "output": 1.00, "cache_read": 0.08}


def estimate_cost(
    model: str,
    tokens_in: int,
    tokens_out: int,
    cache_read: int = 0,
) -> float:
    """Compute USD cost from token counts and model pricing."""
    pricing = MODEL_PRICING.get(model, _DEFAULT_PRICING)
    return (
        tokens_in * pricing["input"]
        + tokens_out * pricing["output"]
        + cache_read * pricing.get("cache_read", 0.0)
    ) / 1_000_000


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class LLMBudgetConfig:
    """Budget limits for LLM API spending.

    Three-layer defense (any layer tripping causes heuristic fallback):

    1. ``total_budget_usd`` — lifetime hard ceiling (ruin prevention).
       Start at $25 (your Anthropic credits). Raise as trading profits
       come in — like Kelly sizing your API spend against your bankroll.
    2. ``monthly_limit_usd`` — pace control. Prevents burning the total
       budget in one aggressive month.
    3. ``daily_limit_usd`` — burst protection. Prevents a runaway batch
       job from eating a week of budget in one day.
    """

    total_budget_usd: float = 25.00  # Lifetime hard ceiling (raise as profits grow)
    daily_limit_usd: float = 1.00
    monthly_limit_usd: float = 20.00
    budget_file: str = "data/llm_budget.json"


# ---------------------------------------------------------------------------
# Tracker
# ---------------------------------------------------------------------------


@dataclass
class _SpendRecord:
    """A single spend event."""

    timestamp: str
    module: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float


@dataclass
class _BudgetState:
    """Persisted budget state."""

    total_spend: float = 0.0  # lifetime USD
    daily_spend: dict[str, float] = field(default_factory=dict)  # date_str → USD
    monthly_spend: dict[str, float] = field(default_factory=dict)  # month_str → USD
    module_spend: dict[str, float] = field(default_factory=dict)  # module → USD total
    records: list[dict] = field(default_factory=list)  # recent records


class LLMBudgetTracker:
    """Centralized LLM API budget tracker.

    Thread-safe: No. Designed for single-threaded asyncio (same as rest of Sibyl).

    Parameters
    ----------
    config : LLMBudgetConfig | None
        Limits and persistence path.
    """

    def __init__(self, config: LLMBudgetConfig | None = None) -> None:
        self._config = config or LLMBudgetConfig()
        self._state = _BudgetState()
        self._load()

    # -- Public API ---------------------------------------------------------

    def can_spend(self, estimated_cost_usd: float) -> bool:
        """Check whether spending ``estimated_cost_usd`` would stay within limits.

        Returns ``False`` if any of the three budget layers would be exceeded:
        total (lifetime), monthly, or daily.
        Does NOT record the spend — call :meth:`record_spend` after the API call.
        """
        # Layer 1: Total lifetime budget (ruin prevention)
        if self._state.total_spend + estimated_cost_usd > self._config.total_budget_usd:
            logger.warning(
                "LLM total budget would be exceeded ($%.4f + $%.4f > $%.2f)",
                self._state.total_spend,
                estimated_cost_usd,
                self._config.total_budget_usd,
            )
            return False

        today = self._today()
        month = self._month()
        daily_so_far = self._state.daily_spend.get(today, 0.0)
        monthly_so_far = self._state.monthly_spend.get(month, 0.0)

        # Layer 2: Monthly pace control
        if monthly_so_far + estimated_cost_usd > self._config.monthly_limit_usd:
            logger.warning(
                "LLM monthly budget would be exceeded ($%.4f + $%.4f > $%.2f)",
                monthly_so_far,
                estimated_cost_usd,
                self._config.monthly_limit_usd,
            )
            return False

        # Layer 3: Daily burst protection
        if daily_so_far + estimated_cost_usd > self._config.daily_limit_usd:
            logger.warning(
                "LLM daily budget would be exceeded ($%.4f + $%.4f > $%.2f)",
                daily_so_far,
                estimated_cost_usd,
                self._config.daily_limit_usd,
            )
            return False

        return True

    def record_spend(
        self,
        actual_cost_usd: float,
        module: str,
        model: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> None:
        """Record actual spend after a successful API call.

        Persists state to disk after recording.
        """
        today = self._today()
        month = self._month()

        self._state.total_spend += actual_cost_usd
        self._state.daily_spend[today] = self._state.daily_spend.get(today, 0.0) + actual_cost_usd
        self._state.monthly_spend[month] = (
            self._state.monthly_spend.get(month, 0.0) + actual_cost_usd
        )
        self._state.module_spend[module] = (
            self._state.module_spend.get(module, 0.0) + actual_cost_usd
        )

        record = {
            "timestamp": datetime.now(UTC).isoformat(),
            "module": module,
            "model": model,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": actual_cost_usd,
        }
        # Keep last 500 records to avoid unbounded growth
        self._state.records.append(record)
        if len(self._state.records) > 500:
            self._state.records = self._state.records[-500:]

        logger.info(
            "LLM API call: module=%s model=%s tokens=%d→%d cost=$%.4f "
            "daily=$%.4f/$%.2f total=$%.4f/$%.2f",
            module,
            model,
            tokens_in,
            tokens_out,
            actual_cost_usd,
            self._state.daily_spend.get(today, 0.0),
            self._config.daily_limit_usd,
            self._state.total_spend,
            self._config.total_budget_usd,
        )

        self._save()

    def total_remaining(self) -> float:
        """USD remaining in lifetime budget."""
        return max(0.0, self._config.total_budget_usd - self._state.total_spend)

    def total_spent(self) -> float:
        """USD spent lifetime."""
        return self._state.total_spend

    def daily_remaining(self) -> float:
        """USD remaining in today's daily budget."""
        spent = self._state.daily_spend.get(self._today(), 0.0)
        return max(0.0, self._config.daily_limit_usd - spent)

    def monthly_remaining(self) -> float:
        """USD remaining in this month's budget."""
        spent = self._state.monthly_spend.get(self._month(), 0.0)
        return max(0.0, self._config.monthly_limit_usd - spent)

    def daily_spent(self) -> float:
        """USD spent today."""
        return self._state.daily_spend.get(self._today(), 0.0)

    def monthly_spent(self) -> float:
        """USD spent this month."""
        return self._state.monthly_spend.get(self._month(), 0.0)

    def usage_report(self) -> dict:
        """Return a summary dict suitable for CLI display or dashboard."""
        today = self._today()
        month = self._month()
        return {
            "total_spent_usd": self._state.total_spend,
            "total_budget_usd": self._config.total_budget_usd,
            "total_remaining_usd": self.total_remaining(),
            "daily_spent_usd": self._state.daily_spend.get(today, 0.0),
            "daily_limit_usd": self._config.daily_limit_usd,
            "daily_remaining_usd": self.daily_remaining(),
            "monthly_spent_usd": self._state.monthly_spend.get(month, 0.0),
            "monthly_limit_usd": self._config.monthly_limit_usd,
            "monthly_remaining_usd": self.monthly_remaining(),
            "module_breakdown": dict(self._state.module_spend),
            "recent_records": self._state.records[-10:],
        }

    @property
    def config(self) -> LLMBudgetConfig:
        return self._config

    # -- Persistence --------------------------------------------------------

    def _load(self) -> None:
        """Load state from JSON file if it exists."""
        path = Path(self._config.budget_file)
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text())
            self._state.total_spend = float(data.get("total_spend", 0.0))
            self._state.daily_spend = data.get("daily_spend", {})
            self._state.monthly_spend = data.get("monthly_spend", {})
            self._state.module_spend = data.get("module_spend", {})
            self._state.records = data.get("records", [])
        except (json.JSONDecodeError, OSError):
            logger.warning("Failed to load LLM budget state from %s", path)

    def _save(self) -> None:
        """Persist state to JSON."""
        path = Path(self._config.budget_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "total_spend": self._state.total_spend,
            "daily_spend": self._state.daily_spend,
            "monthly_spend": self._state.monthly_spend,
            "module_spend": self._state.module_spend,
            "records": self._state.records,
        }
        try:
            path.write_text(json.dumps(data, indent=2))
        except OSError:
            logger.warning("Failed to save LLM budget state to %s", path)

    # -- Helpers ------------------------------------------------------------

    @staticmethod
    def _today() -> str:
        """Current UTC date as YYYY-MM-DD."""
        return datetime.now(UTC).strftime("%Y-%m-%d")

    @staticmethod
    def _month() -> str:
        """Current UTC month as YYYY-MM."""
        return datetime.now(UTC).strftime("%Y-%m")
