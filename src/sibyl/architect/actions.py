"""Action catalog — guardrail-checked execution of architect decisions.

Each action calls existing infrastructure:
  - retrain → SupervisorRetrainer
  - pause/resume → ConfigAdjuster
  - adjust_params → ConfigAdjuster
  - rebalance → PortfolioOrchestrator
  - escalate → logging + alert (no automated action)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sibyl.architect.config import GuardrailsConfig

logger = logging.getLogger(__name__)


class ActionCatalog:
    """Executes architect-recommended actions with guardrail enforcement.

    Tracks daily action counts to enforce guardrail limits.
    """

    def __init__(
        self,
        guardrails: GuardrailsConfig | None = None,
        *,
        dry_run: bool = True,
    ) -> None:
        self._guardrails = guardrails or GuardrailsConfig()
        self._dry_run = dry_run
        # Daily counters (reset on date change)
        self._counter_date: str = ""
        self._retrain_count: int = 0
        self._adjust_count: int = 0

    def execute(self, action: dict[str, Any]) -> bool:
        """Execute a single action if guardrails permit.

        Returns True if the action was executed, False if blocked.
        """
        self._maybe_reset_counters()
        action_type = action.get("type", "")

        if not self._guardrails_permit(action_type):
            logger.warning(
                "Action blocked by guardrails: %s (retrains=%d/%d, adjusts=%d/%d)",
                action_type,
                self._retrain_count,
                self._guardrails.max_retrains_per_day,
                self._adjust_count,
                self._guardrails.max_param_adjustments_per_day,
            )
            return False

        if self._dry_run:
            logger.info("Dry run — would execute: %s", action)
            return True

        dispatch = {
            "retrain": self._do_retrain,
            "pause": self._do_pause,
            "resume": self._do_resume,
            "adjust_params": self._do_adjust_params,
            "rebalance": self._do_rebalance,
            "escalate": self._do_escalate,
        }

        handler = dispatch.get(action_type)
        if handler is None:
            logger.warning("Unknown action type: %s", action_type)
            return False

        try:
            handler(action)
            return True
        except Exception:
            logger.warning("Action execution failed: %s", action, exc_info=True)
            return False

    # -- Guardrails ----------------------------------------------------------

    def _guardrails_permit(self, action_type: str) -> bool:
        """Check if an action is within guardrail limits."""
        if action_type == "retrain":
            return self._retrain_count < self._guardrails.max_retrains_per_day
        if action_type == "adjust_params":
            return self._adjust_count < self._guardrails.max_param_adjustments_per_day
        # pause, resume, rebalance, escalate are always allowed
        return True

    def _maybe_reset_counters(self) -> None:
        """Reset daily counters on date change."""
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        if today != self._counter_date:
            self._counter_date = today
            self._retrain_count = 0
            self._adjust_count = 0

    # -- Action handlers -----------------------------------------------------

    def _do_retrain(self, action: dict[str, Any]) -> None:
        """Queue a domain for retraining via supervisor state."""
        from sibyl.supervisor.state import PendingRefit, SupervisorState

        domain = action.get("domain", "")
        state = SupervisorState.load("data/supervisor_state.json")

        refit = PendingRefit(
            domain=domain,
            reason=f"architect: {action.get('reasoning', 'LLM recommendation')}",
            confidence=action.get("confidence", 0.5),
            accuracy_posterior=0.0,
            n_observations=0,
            queued_at=datetime.now(UTC).isoformat(),
        )
        state.add_pending_refit(refit)
        state.save("data/supervisor_state.json")
        self._retrain_count += 1
        logger.info("Queued retrain for %s", domain)

    def _do_pause(self, action: dict[str, Any]) -> None:
        """Pause trading for a domain via ConfigAdjuster."""
        from sibyl.monitoring.config_adjuster import ConfigAdjuster

        domain = action.get("domain", "")
        adjuster = ConfigAdjuster()
        adjuster.set(
            "kill_switch_active",
            True,
            reason=f"architect pause: {action.get('reasoning', '')}",
        )
        logger.info("Paused trading for %s", domain)

    def _do_resume(self, action: dict[str, Any]) -> None:
        """Resume trading by clearing kill switch."""
        from sibyl.monitoring.config_adjuster import ConfigAdjuster

        adjuster = ConfigAdjuster()
        adjuster.set(
            "kill_switch_active",
            False,
            reason=f"architect resume: {action.get('reasoning', '')}",
        )
        logger.info("Resumed trading for %s", action.get("domain", ""))

    def _do_adjust_params(self, action: dict[str, Any]) -> None:
        """Adjust a trading parameter via ConfigAdjuster."""
        from sibyl.monitoring.config_adjuster import ConfigAdjuster

        param = action.get("action", "")
        value = action.get("value")
        if not param or value is None:
            logger.warning("adjust_params missing param or value: %s", action)
            return

        adjuster = ConfigAdjuster()
        adjuster.set(
            param,
            value,
            reason=f"architect: {action.get('reasoning', '')}",
        )
        self._adjust_count += 1
        logger.info("Adjusted %s = %s", param, value)

    @staticmethod
    def _do_rebalance(action: dict[str, Any]) -> None:
        """Trigger portfolio rebalance."""
        logger.info(
            "Rebalance requested: %s",
            action.get("reasoning", ""),
        )
        # PortfolioOrchestrator integration — triggers allocation.json rewrite
        # For paper trading, this is informational only
        try:
            import pandas as pd

            from sibyl.trading.portfolio_orchestrator import PortfolioOrchestrator

            orchestrator = PortfolioOrchestrator()
            orchestrator.allocate(pd.DataFrame())
            logger.info("Portfolio rebalance completed")
        except Exception:
            logger.warning("Rebalance failed", exc_info=True)

    @staticmethod
    def _do_escalate(action: dict[str, Any]) -> None:
        """Log an escalation — no automated action, just visibility."""
        logger.warning(
            "ESCALATION: domain=%s reason=%s confidence=%.2f",
            action.get("domain", "?"),
            action.get("reasoning", "?"),
            action.get("confidence", 0),
        )
