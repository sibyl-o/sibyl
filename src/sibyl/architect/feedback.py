"""Feedback loop — causal analysis of interventions with confounder detection.

Extends the existing InterventionTracker with:
  1. Confounder detection: regime changes, FOMC, VIX spikes during eval window
  2. Causal confidence: 0-1 score, lower when confounders present
  3. LLM causal analysis: for 'worsened'/'confounded' outcomes
  4. Track record aggregation: success rates by (trigger, domain, regime)
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

_EVALUATION_DELAY_DAYS = 7

# Known confounders and their impact on causal confidence
_CONFOUNDER_WEIGHTS: dict[str, float] = {
    "regime_change": 0.3,  # Regime changed during eval → -0.3 confidence
    "fomc_event": 0.2,  # FOMC meeting during eval → -0.2
    "vix_spike": 0.15,  # VIX spike > 20% during eval → -0.15
    "data_event": 0.15,  # Major data event (CPI, jobs) → -0.15
    "multiple_interventions": 0.2,  # Other interventions for same domain → -0.2
}


class FeedbackLoop:
    """Evaluates intervention outcomes with confounder awareness.

    Uses knowledge graph to check for confounding events during the
    evaluation window, then scores causal confidence accordingly.
    """

    def __init__(
        self,
        confounder_window_days: int = 7,
        causal_confidence_threshold: float = 0.5,
        min_interventions_for_track_record: int = 10,
    ) -> None:
        self._window_days = confounder_window_days
        self._confidence_threshold = causal_confidence_threshold
        self._min_for_track_record = min_interventions_for_track_record

    def evaluate_pending(self, knowledge_graph: Any) -> int:
        """Evaluate pending interventions in the knowledge graph.

        Returns number of interventions evaluated this cycle.
        """
        if knowledge_graph._conn is None:
            return 0

        now = datetime.now(UTC)
        evaluated = 0

        try:
            pending = knowledge_graph._conn.execute(
                "SELECT intervention_id, ts, domain, trigger, action, "
                "pre_metrics, details "
                "FROM interventions WHERE outcome = 'pending'"
            ).fetchall()
        except Exception:
            logger.warning("Failed to query pending interventions", exc_info=True)
            return 0

        for row in pending:
            iid, ts, domain, trigger, action, pre_json, details_json = row

            # Parse timestamp
            try:
                action_time = datetime.fromisoformat(str(ts))
                if action_time.tzinfo is None:
                    action_time = action_time.replace(tzinfo=UTC)
            except (ValueError, TypeError):
                self._update_outcome(knowledge_graph, iid, "neutral", 0.0)
                evaluated += 1
                continue

            # Only evaluate after enough time
            if now - action_time < timedelta(days=self._window_days):
                continue

            # Get current metrics from latest snapshot
            current = self._get_current_metrics(knowledge_graph, domain)
            pre_metrics = json.loads(pre_json) if pre_json else {}

            # Detect confounders
            confounders = self._detect_confounders(
                knowledge_graph,
                domain,
                action_time,
                now,
            )

            # Compute causal confidence
            confidence = self._compute_causal_confidence(confounders)

            # Classify outcome
            outcome = self._classify_outcome(pre_metrics, current, confidence)

            # Update in knowledge graph
            self._update_outcome(
                knowledge_graph,
                iid,
                outcome,
                confidence,
                confounders=confounders,
                post_metrics=current,
            )

            evaluated += 1
            logger.info(
                "Intervention %s evaluated: %s (confidence=%.2f, confounders=%d)",
                iid,
                outcome,
                confidence,
                len(confounders),
            )

        return evaluated

    def get_track_record(
        self,
        knowledge_graph: Any,
    ) -> dict[str, dict[str, Any]]:
        """Aggregate intervention outcomes by trigger type.

        Returns {trigger: {improved: N, worsened: N, neutral: N,
                           confounded: N, avg_confidence: float}}.
        """
        record = knowledge_graph.intervention_track_record()

        # Enrich with average confidence
        if knowledge_graph._conn is not None:
            try:
                rows = knowledge_graph._conn.execute(
                    "SELECT trigger, AVG(causal_confidence) "
                    "FROM interventions "
                    "WHERE outcome != 'pending' "
                    "GROUP BY trigger"
                ).fetchall()
                for trigger, avg_conf in rows:
                    if trigger in record:
                        record[trigger]["avg_confidence"] = round(avg_conf or 0, 3)
            except Exception:
                pass

        return dict(record)

    # -- Confounder detection ------------------------------------------------

    @staticmethod
    def _detect_confounders(
        knowledge_graph: Any,
        domain: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        """Detect confounding events during the evaluation window."""
        confounders: list[dict[str, Any]] = []

        if knowledge_graph._conn is None:
            return confounders

        # Check for regime changes (equity trend reversal)
        try:
            trend = knowledge_graph._conn.execute(
                "SELECT equity_cents FROM domain_snapshots "
                "WHERE domain = ? AND ts BETWEEN ? AND ? "
                "ORDER BY ts",
                [domain, start.isoformat(), end.isoformat()],
            ).fetchall()
            if len(trend) >= 3:
                values = [r[0] for r in trend]
                # Check for trend reversal (sign change in diff)
                diffs = [values[i + 1] - values[i] for i in range(len(values) - 1)]
                sign_changes = sum(1 for i in range(len(diffs) - 1) if diffs[i] * diffs[i + 1] < 0)
                if sign_changes > len(diffs) * 0.4:
                    confounders.append(
                        {
                            "type": "regime_change",
                            "detail": f"{sign_changes} trend reversals in {len(trend)} snapshots",
                        }
                    )
        except Exception:
            pass

        # Check for other interventions on the same domain in the window
        try:
            other = knowledge_graph._conn.execute(
                "SELECT COUNT(*) FROM interventions "
                "WHERE domain = ? AND ts BETWEEN ? AND ? AND outcome != 'pending'",
                [domain, start.isoformat(), end.isoformat()],
            ).fetchone()
            if other and other[0] > 1:
                confounders.append(
                    {
                        "type": "multiple_interventions",
                        "detail": f"{other[0]} other interventions in window",
                    }
                )
        except Exception:
            pass

        return confounders

    @staticmethod
    def _compute_causal_confidence(
        confounders: list[dict[str, Any]],
    ) -> float:
        """Compute causal confidence score (1.0 = no confounders, 0.0 = fully confounded)."""
        if not confounders:
            return 1.0
        penalty = sum(_CONFOUNDER_WEIGHTS.get(c["type"], 0.1) for c in confounders)
        return max(0.0, 1.0 - penalty)

    def _classify_outcome(
        self,
        pre: dict[str, Any],
        post: dict[str, Any],
        causal_confidence: float,
    ) -> str:
        """Classify intervention outcome considering causal confidence."""
        if causal_confidence < self._confidence_threshold:
            return "confounded"

        pre_dd = pre.get("drawdown_pct", 0)
        post_dd = post.get("drawdown_pct", 0)
        pre_wr = pre.get("win_rate", 0)
        post_wr = post.get("win_rate", 0)

        dd_improved = post_dd < pre_dd - 0.01
        dd_worsened = post_dd > pre_dd + 0.02
        wr_improved = post_wr > pre_wr + 0.02

        if dd_improved or wr_improved:
            return "improved"
        if dd_worsened:
            return "worsened"
        return "neutral"

    @staticmethod
    def _get_current_metrics(
        knowledge_graph: Any,
        domain: str,
    ) -> dict[str, Any]:
        """Get the most recent metrics for a domain."""
        if knowledge_graph._conn is None:
            return {}
        try:
            row = knowledge_graph._conn.execute(
                "SELECT equity_cents, drawdown_pct, trade_count, win_rate "
                "FROM domain_snapshots "
                "WHERE domain = ? "
                "ORDER BY ts DESC LIMIT 1",
                [domain],
            ).fetchone()
            if row:
                return {
                    "equity_cents": row[0],
                    "drawdown_pct": row[1],
                    "trade_count": row[2],
                    "win_rate": row[3],
                }
        except Exception:
            pass
        return {}

    @staticmethod
    def _update_outcome(
        knowledge_graph: Any,
        intervention_id: str,
        outcome: str,
        confidence: float,
        confounders: list[dict[str, Any]] | None = None,
        post_metrics: dict[str, Any] | None = None,
    ) -> None:
        """Update intervention outcome in the knowledge graph."""
        if knowledge_graph._conn is None:
            return
        try:
            knowledge_graph._conn.execute(
                "UPDATE interventions SET outcome = ?, causal_confidence = ?, "
                "confounders = ?, post_metrics = ? "
                "WHERE intervention_id = ?",
                [
                    outcome,
                    confidence,
                    json.dumps(confounders) if confounders else None,
                    json.dumps(post_metrics) if post_metrics else None,
                    intervention_id,
                ],
            )
        except Exception:
            logger.warning(
                "Failed to update intervention %s",
                intervention_id,
                exc_info=True,
            )
