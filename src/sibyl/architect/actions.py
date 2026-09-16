"""Action catalog — guardrail-checked execution of architect decisions.

Each action calls existing infrastructure:
  - retrain → SupervisorRetrainer
  - pause/resume → domain control request (per-process acknowledgment)
  - adjust_params → ConfigAdjuster
  - rebalance → refused until portfolio return inputs are connected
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

        Returns True if accepted (or simulated), False if blocked/failed.
        Pause/resume acceptance means a request was persisted, not fleet-wide
        application; ``action['control_result']`` carries that distinction.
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

        if self._dry_run:
            logger.info("Dry run — would execute: %s", action)
            return True

        try:
            return handler(action) is not False
        except Exception:
            logger.warning("Action execution failed: %s", action, exc_info=True)
            return False

    # -- Guardrails ----------------------------------------------------------

    def _guardrails_permit(self, action_type: str) -> bool:
        """Check if an action is within guardrail limits."""
        # This is the autonomous entry point; the action body is untrusted LLM
        # output, so a self-asserted "confirmed" flag cannot authorize a bypass.
        if action_type in self._guardrails.require_confirmation_for:
            return False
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
        from sibyl.supervisor.state import PendingRefit, locked_state

        domain = action.get("domain", "")
        if domain not in {"nfl", "nhl", "mlb", "crypto", "economics", "weather", "equities"}:
            raise ValueError(f"Unsupported refit domain: {domain!r}")

        refit = PendingRefit(
            domain=domain,
            reason=f"architect: {action.get('reasoning', 'LLM recommendation')}",
            confidence=action.get("confidence", 0.5),
            accuracy_posterior=0.0,
            n_observations=0,
            queued_at=datetime.now(UTC).isoformat(),
        )
        with locked_state("data/supervisor_state.json") as state:
            state.add_pending_refit(refit)
        self._retrain_count += 1
        logger.info("Queued retrain for %s", domain)

    def _do_pause(self, action: dict[str, Any]) -> None:
        """Request a domain pause; consumers acknowledge their own revision."""
        from sibyl.supervisor.domain_control import request_pause

        domain = action.get("domain", "")
        request = request_pause(
            domain,
            True,
            reason=f"architect pause: {action.get('reasoning', '')}",
        )
        action["control_result"] = {"status": "requested", "revision": request["revision"]}
        logger.info("Requested trading pause for %s", domain)

    def _do_resume(self, action: dict[str, Any]) -> None:
        """Release only the supervisory pause, preserving every risk latch."""
        from sibyl.supervisor.domain_control import request_pause

        request = request_pause(
            action.get("domain", ""),
            False,
            reason=f"architect resume: {action.get('reasoning', '')}",
        )
        action["control_result"] = {"status": "requested", "revision": request["revision"]}
        logger.info("Requested supervisory resume for %s", action.get("domain", ""))

    def _do_adjust_params(self, action: dict[str, Any]) -> bool:
        """Adjust a trading parameter via ConfigAdjuster."""
        from sibyl.monitoring.config_adjuster import ConfigAdjuster

        param = action.get("action", "")
        value = action.get("value")
        if not param or value is None:
            logger.warning("adjust_params missing param or value: %s", action)
            return False

        adjuster = ConfigAdjuster()
        adjuster.set(
            param,
            value,
            reason=f"architect: {action.get('reasoning', '')}",
        )
        self._adjust_count += 1
        logger.info("Adjusted %s = %s", param, value)
        return True

    @staticmethod
    def _do_rebalance(action: dict[str, Any]) -> bool:
        """Refuse until an owned portfolio and validated return history are wired."""
        logger.warning("Rebalance unavailable: no portfolio return-history provider configured")
        return False

    @staticmethod
    def _do_escalate(action: dict[str, Any]) -> None:
        """Log an escalation — no automated action, just visibility."""
        logger.warning(
            "ESCALATION: domain=%s reason=%s confidence=%.2f",
            action.get("domain", "?"),
            action.get("reasoning", "?"),
            action.get("confidence", 0),
        )
