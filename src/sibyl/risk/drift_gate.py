"""Drift gate risk layer — scales position sizes when calibration drift is detected.

Unlike FeatureHealth and KillSwitch which fully block signals, the DriftGate
always approves but reduces quantity via ``scale``.  The RiskManager applies
this scale factor to the signal's quantity before passing it to
PositionLimitChecker.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.monitoring.alert_manager import AlertLevel, AlertManager
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


@dataclass
class DriftGateResult:
    """Result from drift gate check."""

    approved: bool
    scale: float
    is_drifting: bool
    reason: str


class DriftGate:
    """Risk layer that scales position sizes when calibration drift is detected."""

    def __init__(
        self,
        detector: CalibrationDriftDetector,
        alert_manager: AlertManager | None = None,
        scale_factor: float | None = None,
    ) -> None:
        self._detector = detector
        self._alert_manager = alert_manager
        self._scale_factor_override = scale_factor
        self._alerted = False

    def check(self, signal: Signal) -> DriftGateResult:
        try:
            return self._check_inner(signal)
        except Exception:
            logger.error("DriftGate.check() raised, failing open", exc_info=True)
            return DriftGateResult(
                approved=True,
                scale=1.0,
                is_drifting=False,
                reason="drift_check_error",
            )

    def _check_inner(self, signal: Signal) -> DriftGateResult:
        if not self._detector.is_drifting:
            self._alerted = False
            return DriftGateResult(
                approved=True,
                scale=1.0,
                is_drifting=False,
                reason="no_drift",
            )

        scale = (
            self._scale_factor_override
            if self._scale_factor_override is not None
            else self._detector.scale_factor
        )

        if not self._alerted and self._alert_manager:
            self._alert_manager.alert(
                AlertLevel.WARNING,
                "Calibration Drift",
                f"ADWIN detected calibration drift after "
                f"{self._detector._n_updates} settlements — "
                f"scaling positions to {scale:.0%}",
            )
            self._alerted = True

        return DriftGateResult(
            approved=True,
            scale=scale,
            is_drifting=True,
            reason="drift_detected_scaling_applied",
        )
