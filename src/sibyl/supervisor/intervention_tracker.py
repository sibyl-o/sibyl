"""Intervention tracker — meta-learning from supervisor actions.

Every watch cycle, evaluates pending interventions whose per-trigger
horizon has elapsed by comparing pre-metrics to current metrics. Classifies
outcomes as "improved", "worsened", or "neutral" and appends a row to the
``intervention_outcomes.jsonl`` ledger that downstream SSL pipelines
(daily Claude digest, Beta-posterior auto-threshold, RLAIF labels) consume
without needing to walk the in-memory ``Intervention`` dataclasses.

Horizons are per-trigger because the relevant feedback latency varies:
emergency_drawdown should resolve within a day; refit_accuracy needs a
full settlement cycle. See ``outcome_ledger.EVALUATION_HORIZONS_HOURS``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.supervisor.outcome_ledger import (
    DEFAULT_LEDGER_PATH,
    append_outcome,
    horizon_hours_for,
)
from sibyl.supervisor.state import SupervisorState

logger = logging.getLogger(__name__)


class InterventionTracker:
    """Evaluate pending interventions by comparing pre/post metrics.

    Parameters
    ----------
    ledger_path
        Where to append the labelled outcome row when an intervention
        transitions out of ``pending``. Defaults to
        ``data/intervention_outcomes.jsonl`` — override only for tests.
    """

    def __init__(self, ledger_path: str | None = None) -> None:
        self._ledger_path = ledger_path or DEFAULT_LEDGER_PATH

    def evaluate_pending(
        self,
        state: SupervisorState,
        current_metrics: dict[str, dict[str, Any]],
    ) -> int:
        """Check interventions pending evaluation and classify outcomes.

        Each trigger has its own horizon (``horizon_hours_for(trigger)``).
        When elapsed, we record post_metrics from ``current_metrics``,
        classify via :meth:`_classify_outcome`, and append a labelled row
        to the SSL ledger so downstream consumers don't have to re-walk
        the in-memory state.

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

            # Unparseable timestamps shouldn't sit pending forever.
            try:
                action_time = datetime.fromisoformat(intervention.timestamp)
            except ValueError:
                intervention.outcome = "neutral"
                append_outcome(intervention, ledger_path=self._ledger_path)
                evaluated += 1
                continue

            horizon = timedelta(hours=horizon_hours_for(intervention.trigger))
            if now - action_time < horizon:
                continue

            domain_metrics = current_metrics.get(intervention.domain)
            if domain_metrics is None:
                # Domain went silent — can't grade. Mark neutral so the
                # row still lands in the ledger as a known-unknown
                # (otherwise dormant domains' interventions never close).
                intervention.outcome = "neutral"
                append_outcome(intervention, ledger_path=self._ledger_path)
                evaluated += 1
                continue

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
            append_outcome(intervention, ledger_path=self._ledger_path)
            evaluated += 1

            logger.info(
                "Intervention %s/%s evaluated: %s (horizon=%.0fh)",
                intervention.domain,
                intervention.trigger,
                intervention.outcome,
                horizon.total_seconds() / 3600,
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
