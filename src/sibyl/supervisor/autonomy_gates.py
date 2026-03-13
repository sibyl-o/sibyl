"""Autonomy level gates for supervisor decision-making.

Implements a 4-level autonomy system that gates supervisor actions based
on track record, model health, and market conditions.

Levels:
    0 = observe: Log only, no actions
    1 = recommend: Propose actions, require human approval
    2 = act-confirm: Execute and notify, human can override
    3 = autonomous: Full autonomy within guardrails

Gate evaluation combines:
    - Intervention track record (success rate of past actions)
    - Model health (calibration drift, accuracy degradation)
    - Time in production (maturity)
    - Market volatility regime

Reference: autonomy-level-supervisor-gates [infrastructure, P3].
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

# Autonomy levels
OBSERVE = 0
RECOMMEND = 1
ACT_CONFIRM = 2
AUTONOMOUS = 3

LEVEL_NAMES = {
    OBSERVE: "observe",
    RECOMMEND: "recommend",
    ACT_CONFIRM: "act-confirm",
    AUTONOMOUS: "autonomous",
}


@dataclass(frozen=True)
class AutonomyGateConfig:
    """Configuration for autonomy gate evaluation."""

    # Global maximum autonomy level
    global_max_level: int = ACT_CONFIRM

    # Intervention success thresholds for level promotion
    min_interventions_for_recommend: int = 5
    min_success_rate_for_recommend: float = 0.50

    min_interventions_for_act_confirm: int = 15
    min_success_rate_for_act_confirm: float = 0.65

    min_interventions_for_autonomous: int = 30
    min_success_rate_for_autonomous: float = 0.75

    # Maturity (hours since first intervention)
    min_hours_for_recommend: float = 24.0
    min_hours_for_act_confirm: float = 168.0   # 1 week
    min_hours_for_autonomous: float = 720.0    # 30 days

    # Health checks — any failure downgrades to OBSERVE
    max_calibration_drift: float = 0.10
    max_accuracy_degradation: float = 0.05
    crisis_regime_max_level: int = RECOMMEND


@dataclass
class AutonomyState:
    """Current autonomy evaluation result."""

    level: int
    level_name: str
    reason: str
    success_rate: float
    n_interventions: int
    n_successful: int
    hours_active: float
    health_ok: bool
    crisis_mode: bool

    @property
    def can_act(self) -> bool:
        return self.level >= ACT_CONFIRM

    @property
    def is_autonomous(self) -> bool:
        return self.level == AUTONOMOUS


class GateEvaluator:
    """Evaluate autonomy level based on track record and health.

    Stateless: each call takes current metrics and returns the
    appropriate autonomy level.
    """

    def __init__(self, config: AutonomyGateConfig | None = None) -> None:
        self._config = config or AutonomyGateConfig()

    @property
    def config(self) -> AutonomyGateConfig:
        return self._config

    def evaluate(
        self,
        interventions: list[dict[str, Any]],
        *,
        calibration_drift: float = 0.0,
        accuracy_delta: float = 0.0,
        crisis_regime: bool = False,
        first_intervention_time: str | None = None,
    ) -> AutonomyState:
        """Evaluate the current autonomy level.

        Parameters
        ----------
        interventions : list[dict]
            Past interventions, each with an "outcome" key
            ("improved", "worsened", "neutral", "pending").
        calibration_drift : float
            Current calibration drift magnitude.
        accuracy_delta : float
            Accuracy change (negative = degradation).
        crisis_regime : bool
            Whether market is in crisis regime.
        first_intervention_time : str | None
            ISO 8601 timestamp of first intervention.

        Returns
        -------
        AutonomyState
        """
        cfg = self._config

        # Filter to resolved interventions
        resolved = [
            i for i in interventions
            if i.get("outcome") in ("improved", "worsened", "neutral")
        ]

        n_resolved = len(resolved)
        n_successful = sum(
            1 for i in resolved if i["outcome"] == "improved"
        )
        success_rate = n_successful / n_resolved if n_resolved > 0 else 0.0

        # Hours active
        hours_active = 0.0
        if first_intervention_time:
            try:
                first_dt = datetime.fromisoformat(first_intervention_time)
                if first_dt.tzinfo is None:
                    first_dt = first_dt.replace(tzinfo=UTC)
                hours_active = (
                    datetime.now(UTC) - first_dt
                ).total_seconds() / 3600.0
            except ValueError:
                pass

        # Health checks
        health_ok = (
            calibration_drift <= cfg.max_calibration_drift
            and accuracy_delta >= -cfg.max_accuracy_degradation
        )

        # Start from highest and work down
        level = OBSERVE
        reason = "default: observe"

        if not health_ok:
            reason = (
                f"health check failed: drift={calibration_drift:.3f}, "
                f"acc_delta={accuracy_delta:.3f}"
            )
        elif crisis_regime:
            level = min(cfg.crisis_regime_max_level, cfg.global_max_level)
            reason = f"crisis regime: capped at {LEVEL_NAMES[level]}"
        else:
            # Evaluate based on track record
            if (
                n_resolved >= cfg.min_interventions_for_autonomous
                and success_rate >= cfg.min_success_rate_for_autonomous
                and hours_active >= cfg.min_hours_for_autonomous
            ):
                level = AUTONOMOUS
                reason = (
                    f"autonomous: {n_successful}/{n_resolved} success "
                    f"({success_rate:.0%}), {hours_active:.0f}h active"
                )
            elif (
                n_resolved >= cfg.min_interventions_for_act_confirm
                and success_rate >= cfg.min_success_rate_for_act_confirm
                and hours_active >= cfg.min_hours_for_act_confirm
            ):
                level = ACT_CONFIRM
                reason = (
                    f"act-confirm: {n_successful}/{n_resolved} success "
                    f"({success_rate:.0%}), {hours_active:.0f}h active"
                )
            elif (
                n_resolved >= cfg.min_interventions_for_recommend
                and success_rate >= cfg.min_success_rate_for_recommend
                and hours_active >= cfg.min_hours_for_recommend
            ):
                level = RECOMMEND
                reason = (
                    f"recommend: {n_successful}/{n_resolved} success "
                    f"({success_rate:.0%}), {hours_active:.0f}h active"
                )
            else:
                reason = (
                    f"observe: {n_resolved} resolved interventions, "
                    f"{hours_active:.0f}h active"
                )

        # Apply global cap
        level = min(level, cfg.global_max_level)

        return AutonomyState(
            level=level,
            level_name=LEVEL_NAMES[level],
            reason=reason,
            success_rate=round(success_rate, 4),
            n_interventions=n_resolved,
            n_successful=n_successful,
            hours_active=round(hours_active, 2),
            health_ok=health_ok,
            crisis_mode=crisis_regime,
        )
