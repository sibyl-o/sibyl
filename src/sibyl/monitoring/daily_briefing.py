"""Daily portfolio briefing generator using Claude.

Produces a structured daily summary covering:
- Portfolio performance across all domains
- Notable trades with explanations
- Upcoming catalysts and risk warnings
- Action items (rebalance, drift, opportunities)

Output: structured text for terminal display + optional webhook.

The ``anthropic`` package is an optional dependency.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime

from sibyl.llm_budget import LLMBudgetTracker, estimate_cost

logger = logging.getLogger(__name__)

try:
    from sibyl import claude_cli as anthropic

    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False


_BRIEFING_PROMPT = (
    "You are a portfolio analyst generating a concise daily briefing.\n\n"
    "Portfolio data:\n{portfolio_data}\n\n"
    "Recent trades:\n{recent_trades}\n\n"
    "Market context:\n{market_context}\n\n"
    "Generate a daily briefing. Respond with ONLY valid JSON (no markdown):\n"
    '{{"summary": "<2-3 sentence portfolio overview>",'
    ' "performance": {{"total_pnl_cents": <int>, "domain_breakdown": {{<domain: pnl_cents>}},'
    '   "sharpe_estimate": <float or null>, "max_drawdown_pct": <float or null>}},'
    ' "notable_trades": [<up to 3 trades with 1-sentence explanations>],'
    ' "risk_warnings": [<0-3 specific risk concerns>],'
    ' "upcoming_catalysts": [<0-3 upcoming events that could affect positions>],'
    ' "action_items": [<0-3 recommended actions>],'
    ' "confidence": <float 0-1 in the quality of this briefing>}}'
)


@dataclass(frozen=True)
class DailyBriefing:
    """Structured daily portfolio briefing."""

    date: str = ""
    summary: str = ""
    total_pnl_cents: int = 0
    domain_breakdown: dict[str, int] = field(default_factory=dict)
    sharpe_estimate: float | None = None
    max_drawdown_pct: float | None = None
    notable_trades: list[str] = field(default_factory=list)
    risk_warnings: list[str] = field(default_factory=list)
    upcoming_catalysts: list[str] = field(default_factory=list)
    action_items: list[str] = field(default_factory=list)
    confidence: float = 0.0
    used_llm: bool = False


@dataclass
class BriefingConfig:
    """Configuration for the briefing generator."""

    api_key: str = ""
    model: str = "claude-haiku-4-5-20251001"
    max_tokens: int = 600
    temperature: float = 0.0
    enabled: bool = True


class ClaudeBriefingGenerator:
    """Generate daily portfolio briefings.

    Parameters
    ----------
    config : BriefingConfig | None
        API key and model settings.
    """

    def __init__(
        self,
        config: BriefingConfig | None = None,
        budget: LLMBudgetTracker | None = None,
    ) -> None:
        self._config = config or BriefingConfig()
        self._budget = budget
        api_key = self._config.api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        self._use_llm = self._config.enabled and _HAS_ANTHROPIC and bool(api_key)
        self._client = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=api_key)

    def generate(
        self,
        portfolio_data: str,
        recent_trades: str = "",
        market_context: str = "",
    ) -> DailyBriefing:
        """Generate a daily briefing.

        Parameters
        ----------
        portfolio_data : str
            Formatted portfolio summary (positions, P&L, balances).
        recent_trades : str
            Recent trade log entries.
        market_context : str
            Market conditions (VIX, regime, upcoming events).

        Returns
        -------
        DailyBriefing
            Structured briefing.
        """
        if self._budget and not self._budget.can_spend(0.008):
            return self._generate_heuristic(portfolio_data)

        if self._use_llm and self._client is not None:
            try:
                return self._generate_llm(portfolio_data, recent_trades, market_context)
            except Exception:
                logger.warning(
                    "Claude briefing generation failed, using heuristic",
                    exc_info=True,
                )
        return self._generate_heuristic(portfolio_data)

    def format_terminal(self, briefing: DailyBriefing) -> str:
        """Format a briefing for terminal display."""
        lines = [
            f"{'=' * 60}",
            f"  SIBYL DAILY BRIEFING — {briefing.date}",
            f"{'=' * 60}",
            "",
            briefing.summary,
            "",
            f"  P&L: ${briefing.total_pnl_cents / 100:.2f}",
        ]
        if briefing.domain_breakdown:
            lines.append("  Domain breakdown:")
            for domain, pnl in briefing.domain_breakdown.items():
                lines.append(f"    {domain}: ${pnl / 100:.2f}")
        if briefing.sharpe_estimate is not None:
            lines.append(f"  Sharpe: {briefing.sharpe_estimate:.2f}")
        if briefing.max_drawdown_pct is not None:
            lines.append(f"  Max drawdown: {briefing.max_drawdown_pct:.1%}")

        if briefing.notable_trades:
            lines.extend(["", "  Notable trades:"])
            for t in briefing.notable_trades:
                lines.append(f"    - {t}")

        if briefing.risk_warnings:
            lines.extend(["", "  Risk warnings:"])
            for w in briefing.risk_warnings:
                lines.append(f"    ! {w}")

        if briefing.upcoming_catalysts:
            lines.extend(["", "  Upcoming catalysts:"])
            for c in briefing.upcoming_catalysts:
                lines.append(f"    > {c}")

        if briefing.action_items:
            lines.extend(["", "  Action items:"])
            for a in briefing.action_items:
                lines.append(f"    * {a}")

        lines.extend(["", f"{'=' * 60}"])
        return "\n".join(lines)

    # -- LLM generation ---------------------------------------------------

    def _generate_llm(
        self,
        portfolio_data: str,
        recent_trades: str,
        market_context: str,
    ) -> DailyBriefing:
        """Generate briefing via Claude."""
        prompt = _BRIEFING_PROMPT.format(
            portfolio_data=portfolio_data[:1500],
            recent_trades=recent_trades[:800],
            market_context=market_context[:500],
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
                module="daily_briefing",
                model=self._config.model,
                tokens_in=response.usage.input_tokens,
                tokens_out=response.usage.output_tokens,
            )

        text = getattr(response.content[0], "text", "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        data = json.loads(text)
        perf = data.get("performance", {})

        return DailyBriefing(
            date=datetime.now().strftime("%Y-%m-%d"),
            summary=str(data.get("summary", "")),
            total_pnl_cents=int(perf.get("total_pnl_cents", 0)),
            domain_breakdown={k: int(v) for k, v in perf.get("domain_breakdown", {}).items()},
            sharpe_estimate=perf.get("sharpe_estimate"),
            max_drawdown_pct=perf.get("max_drawdown_pct"),
            notable_trades=list(data.get("notable_trades", []))[:3],
            risk_warnings=list(data.get("risk_warnings", []))[:3],
            upcoming_catalysts=list(data.get("upcoming_catalysts", []))[:3],
            action_items=list(data.get("action_items", []))[:3],
            confidence=max(0.0, min(1.0, float(data.get("confidence", 0.5)))),
            used_llm=True,
        )

    # -- Heuristic generation -----------------------------------------------

    def _generate_heuristic(self, portfolio_data: str) -> DailyBriefing:
        """Basic briefing when Claude unavailable."""
        return DailyBriefing(
            date=datetime.now().strftime("%Y-%m-%d"),
            summary=(
                "Daily briefing generated without LLM — portfolio data available for manual review."
            ),
            action_items=["Review portfolio data manually", "Check for upcoming catalysts"],
            confidence=0.2,
            used_llm=False,
        )
