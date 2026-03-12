"""Intervention tracker — meta-learning from supervisor actions.

Every watch cycle, evaluates pending interventions older than 7 days
by comparing pre-metrics to current metrics.  Classifies outcomes as
"improved", "worsened", or "neutral" to build a track record of which
actions actually help.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.supervisor.state import SupervisorState

logger = logging.getLogger(__name__)

_EVALUATION_DELAY_DAYS = 7


class InterventionTracker:
    """Evaluate pending interventions by comparing pre/post metrics."""

    def evaluate_pending(
        self,
        state: SupervisorState,
        current_metrics: dict[str, dict[str, Any]],
    ) -> int:
        """Check interventions pending evaluation and classify outcomes.

        Parameters
        ----------
        state
            Current supervisor state (modified in place).
        current_metrics
            Per-domain metrics from the current watcher cycle.

        Returns
        -------
        int
            Number of interventions evaluated this cycle.
        """
        now = datetime.now(UTC)
        evaluated = 0

        for intervention in state.interventions:
            if intervention.outcome != "pending":
                continue

            # Only evaluate after enough time has passed
            try:
                action_time = datetime.fromisoformat(intervention.timestamp)
            except ValueError:
                intervention.outcome = "neutral"
                evaluated += 1
                continue

            if now - action_time < timedelta(days=_EVALUATION_DELAY_DAYS):
                continue

            domain_metrics = current_metrics.get(intervention.domain)
            if domain_metrics is None:
                intervention.outcome = "neutral"
                evaluated += 1
                continue

            # Compare pre vs post
            intervention.post_metrics = {
                "equity_cents": domain_metrics.get("equity_cents", 0),
                "drawdown_pct": domain_metrics.get("drawdown_pct", 0),
                "win_rate": domain_metrics.get("win_rate", 0),
                "trade_count": domain_metrics.get("trade_count", 0),
            }

            intervention.outcome = self._classify_outcome(
                intervention.pre_metrics,
                intervention.post_metrics,
            )
            evaluated += 1

            logger.info(
                "Intervention %s/%s evaluated: %s",
                intervention.domain,
                intervention.trigger,
                intervention.outcome,
            )

        return evaluated

    @staticmethod
    def _classify_outcome(
        pre: dict[str, Any],
        post: dict[str, Any],
    ) -> str:
        """Classify intervention outcome based on metric changes."""
        # Primary signal: drawdown improvement
        pre_dd = pre.get("drawdown_pct", 0)
        post_dd = post.get("drawdown_pct", 0)

        # Secondary signal: win rate
        pre_wr = pre.get("win_rate", 0)
        post_wr = post.get("win_rate", 0)

        dd_improved = post_dd < pre_dd - 0.01  # 1% improvement threshold
        dd_worsened = post_dd > pre_dd + 0.02  # 2% worsening threshold
        wr_improved = post_wr > pre_wr + 0.02

        if dd_improved or wr_improved:
            return "improved"
        if dd_worsened:
            return "worsened"
        return "neutral"

    def check_sharpe_decay(self, backtest_sr: float, live_sr: float) -> bool:
        """Check if live Sharpe has decayed > 50% from backtest.

        Returns True if overfit is suspected (live < 0.5 * backtest).
        """
        if backtest_sr <= 0:
            return False
        ratio = live_sr / backtest_sr
        if ratio < 0.5:
            logger.warning(
                "Sharpe decay alert: backtest=%.3f live=%.3f ratio=%.2f",
                backtest_sr,
                live_sr,
                ratio,
            )
            return True
        return False

    @staticmethod
    def summarize_track_record(
        interventions: list[Any],
    ) -> dict[str, dict[str, int]]:
        """Summarize intervention outcomes by trigger type.

        Returns {trigger: {improved: N, worsened: N, neutral: N, pending: N}}.
        """
        record: dict[str, dict[str, int]] = {}
        for iv in interventions:
            trigger = iv.trigger if hasattr(iv, "trigger") else iv.get("trigger", "unknown")
            outcome = iv.outcome if hasattr(iv, "outcome") else iv.get("outcome", "pending")
            if trigger not in record:
                record[trigger] = {"improved": 0, "worsened": 0, "neutral": 0, "pending": 0}
            record[trigger][outcome] = record[trigger].get(outcome, 0) + 1
        return record
