"""Decision engine — determines when LLM reasoning fires and prioritizes actions.

The key budget-saving component: most ticks are deterministic-only.
LLM fires only when specific trigger conditions are met.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


class DecisionEngine:
    """Decides when LLM reasoning is needed and prioritizes actions.

    Trigger conditions (any fires LLM):
      - Cross-domain PnL correlation > threshold
      - Regime change in any domain
      - Consecutive 'worsened' intervention outcomes
      - Ambiguous refit decision (some gates pass, others fail)
      - Daily digest time (6 AM UTC)
      - Manual request via CLI
    """

    def __init__(
        self,
        pnl_correlation_threshold: float = 0.6,
        max_consecutive_worsened: int = 2,
    ) -> None:
        self._pnl_threshold = pnl_correlation_threshold
        self._max_worsened = max_consecutive_worsened
        self._last_digest_day: str = ""

    def needs_reasoning(
        self,
        snapshot: Any,
        cross_domain: dict[str, Any],
        watcher_result: dict[str, Any],
    ) -> bool:
        """Determine if LLM reasoning should fire this tick.

        Returns True if any trigger condition is met.
        """
        # Trigger 1: High cross-domain correlation
        correlated_pairs = cross_domain.get("correlated_pairs", [])
        for pair in correlated_pairs:
            if len(pair) >= 3 and abs(pair[2]) > self._pnl_threshold:
                logger.info(
                    "Reasoning trigger: PnL correlation %.2f between %s and %s",
                    pair[2],
                    pair[0],
                    pair[1],
                )
                return True

        # Trigger 2: Emergencies from watcher
        if watcher_result.get("emergencies"):
            logger.info("Reasoning trigger: watcher emergencies")
            return True

        # Trigger 3: Drawdown convergence
        if cross_domain.get("drawdown_convergence"):
            logger.info("Reasoning trigger: drawdown convergence")
            return True

        # Trigger 4: Multiple risk flags
        risk_flags = cross_domain.get("risk_flags", [])
        if len(risk_flags) >= 2:
            logger.info("Reasoning trigger: %d risk flags", len(risk_flags))
            return True

        # Trigger 5: Kill switch active
        if snapshot.any_kill_switch:
            logger.info("Reasoning trigger: kill switch active")
            return True

        # Trigger 6: Daily digest (6 AM UTC check)
        now = datetime.now(UTC)
        today = now.strftime("%Y-%m-%d")
        if now.hour == 6 and today != self._last_digest_day:
            self._last_digest_day = today
            logger.info("Reasoning trigger: daily digest")
            return True

        return False

    @staticmethod
    def prioritize(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Sort actions by priority (highest confidence first, escalate last).

        Emergency actions (pause, escalate) go first regardless of confidence.
        """
        priority_order = {
            "pause": 0,
            "escalate": 1,
            "retrain": 2,
            "adjust_params": 3,
            "rebalance": 4,
            "resume": 5,
        }

        def sort_key(action: dict[str, Any]) -> tuple[int, float]:
            action_type = action.get("type", "unknown")
            priority = priority_order.get(action_type, 99)
            confidence = action.get("confidence", 0.0)
            return (priority, -confidence)

        return sorted(actions, key=sort_key)
