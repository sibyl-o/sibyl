"""Drift gate risk layer — scales position sizes when calibration drift is detected.

Unlike FeatureHealth and KillSwitch which fully block signals, the DriftGate
always approves but reduces quantity via ``scale``.  The RiskManager applies
this scale factor to the signal's quantity before passing it to
PositionLimitChecker.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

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
        research_queue: Any | None = None,
    ) -> None:
        self._detector = detector
        self._alert_manager = alert_manager
        self._scale_factor_override = scale_factor
        self._alerted = False
        # Injected for tests; lazily constructed in prod on first use. None +
        # _queue_init_failed → RETRAIN ticketing disabled (fail-soft, never crashes the gate).
        self._queue = research_queue
        self._queue_init_failed = False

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

        if not self._alerted:
            if self._alert_manager:
                self._alert_manager.alert(
                    AlertLevel.WARNING,
                    "Calibration Drift",
                    f"ADWIN detected calibration drift after "
                    f"{self._detector._n_updates} settlements — "
                    f"scaling positions to {scale:.0%}",
                )

            self._enqueue_retrain_ticket(signal, scale)
            self._alerted = True

        return DriftGateResult(
            approved=True,
            scale=scale,
            is_drifting=True,
            reason="drift_detected_scaling_applied",
        )

    def _get_queue(self) -> Any | None:
        """Return the ResearchQueue (injected or lazily built); None if unavailable."""
        if self._queue is not None:
            return self._queue
        if self._queue_init_failed:
            return None
        try:
            from sibyl.research.queue import ResearchQueue

            self._queue = ResearchQueue()
        except Exception:  # noqa: BLE001 — DB down: disable ticketing, never crash the gate
            self._queue_init_failed = True
            logger.warning(
                "DriftGate: ResearchQueue init failed; RETRAIN ticketing disabled", exc_info=True
            )
            return None
        return self._queue

    def _enqueue_retrain_ticket(self, signal: Signal, scale: float) -> None:
        """Enqueue a RETRAIN ticket for the drifting domain — idempotent, fail-soft-but-LOUD.

        Consumed by ``sibyl.research.retrain_consumer``. ``kind="RETRAIN"`` is now a
        valid ResearchQueue kind, so the enqueue no longer raises a swallowed ValueError
        (the #1079 dead-no-op). A genuine PG fault is logged at WARNING (visible) rather
        than silently dropped, and we dedupe against an already-queued RETRAIN for the
        same domain so repeated drift episodes can't pile up retrains.
        """
        queue = self._get_queue()
        if queue is None:
            return
        domain = signal.domain or "unknown"
        try:
            pending = queue.list_tickets(kind="RETRAIN", status="queued", limit=50)
            if any(
                (t.payload if isinstance(t.payload, dict) else {}).get("domain") == domain
                for t in pending
            ):
                logger.info("DriftGate: RETRAIN already queued for %s; skipping duplicate", domain)
                return
            ticket_id = queue.enqueue(
                kind="RETRAIN",
                payload={
                    "domain": domain,
                    "trigger": "drift_gate",
                    "details": (
                        f"ADWIN detected calibration drift after "
                        f"{self._detector._n_updates} settlements"
                    ),
                    "scale_applied": scale,
                },
                priority=4,
            )
            logger.info("DriftGate: enqueued RETRAIN ticket %s for %s", ticket_id, domain)
        except Exception:  # noqa: BLE001 — PG fault must not crash the trade path; log LOUDLY
            logger.warning(
                "DriftGate: failed to enqueue RETRAIN ticket for %s (continuing)",
                domain,
                exc_info=True,
            )
