"""Calibration drift detector — ADWIN-based distribution shift monitor.

Feeds absolute YES-space prediction error ``|prob_yes - outcome|`` into River's
ADWIN algorithm.  When the error stream's mean shifts upward, ``is_drifting``
becomes True and ``scale_factor`` drops to the configured value (default 0.5).

On the rising edge of ``is_drifting`` the detector publishes a
``drift_detected`` event through the module-level
``AnomalyToTicketSubscriber`` (when one is registered via
``learning.anomaly_to_ticket.set_subscriber``). Subscriber dedup + rate
cap protect downstream from ticket floods.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from river.drift import ADWIN

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


class CalibrationDriftDetector:
    """ADWIN-based drift detector for calibration error streams."""

    def __init__(
        self,
        delta: float = 0.002,
        scale_factor: float = 0.5,
        *,
        domain: str | None = None,
        model: str | None = None,
    ) -> None:
        self._delta = delta
        self._scale_factor = scale_factor
        self._domain = domain
        self._model = model
        self._adwin = ADWIN(delta=delta)
        self._is_drifting = False
        self._drift_count = 0
        self._n_updates = 0
        self._non_drift_streak = 0

    # -- SettlementSubscriber protocol ------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        # The wire confidence is side-relative; the outcome is always YES-space.
        # A side change alone must not look like a calibration regime change.
        p_yes = event.prob_yes
        if p_yes is None:
            return
        error = abs(p_yes - float(event.outcome))
        self._adwin.update(error)
        if self._adwin.drift_detected:
            if not self._is_drifting:
                self._drift_count += 1
                logger.warning(
                    "ADWIN drift detected after %d updates (drift episode #%d)",
                    self._n_updates + 1,
                    self._drift_count,
                )
                # Rising-edge: publish a drift_detected anomaly. Settlement
                # event carries the live domain — prefer it over the
                # constructor default so a single shared detector still
                # produces accurate per-domain payloads.
                self._publish_drift(event)
            self._is_drifting = True
            self._non_drift_streak = 0
        else:
            self._non_drift_streak += 1
            # Clear drift flag after sustained stable period
            if self._is_drifting and self._non_drift_streak >= 200:
                self._is_drifting = False
                logger.info(
                    "Drift recovered after %d stable updates",
                    self._non_drift_streak,
                )
        self._n_updates += 1

    # -- Anomaly publisher ------------------------------------------------

    def _publish_drift(self, event: SettlementEvent) -> None:
        """Forward a rising-edge drift to the AnomalyToTicketSubscriber.

        Best-effort. Subscriber may be None (tests, dashboard-only
        deployments) — silently skip. Carries ``drift_confirmed=True`` (the
        real signal the detector measured) so ``drift_route`` enqueues a
        HYPOTHESIS ticket without a fabricated PSI.
        """
        try:
            from sibyl.learning.anomaly_to_ticket import get_subscriber
        except Exception:
            return
        subscriber = get_subscriber()
        if subscriber is None:
            return
        # ADR-021 P0-F (real drift→ticket, no fabricated number): ADWIN genuinely
        # detected drift on the calibration-error stream, but its running
        # estimation is a mean ``|prob_yes - outcome|``, NOT a
        # population-stability index. The old ``max(float(estimation), 0.31)``
        # floor relabeled that mean as a PSI and forced it above the router's
        # ``psi > 0.3`` gate — fabricating a severity the detector never measured.
        # We emit no PSI (``psi=None``) and instead carry the REAL signal the
        # detector DOES have: ``drift_confirmed=True`` (ADWIN's Hoeffding-bounded
        # rising-edge detection) plus the measured ``adwin_mean_error`` magnitude
        # for observability. ``drift_route`` gates a ticket on ``drift_confirmed``
        # when no numeric PSI is present, so genuine drift fires a HYPOTHESIS
        # ticket again — without the lie. ``severity="unknown"`` is honest: the
        # magnitude is unquantified; the router applies the ticket policy.
        try:
            adwin_mean_error: float | None = float(self._adwin.estimation)
        except Exception:
            adwin_mean_error = None
        domain = getattr(event, "domain", None) or self._domain or "unknown"
        feature = "calibration_error"
        payload = {
            "domain": domain,
            "feature": feature,
            "psi": None,  # honest: ADWIN estimation is not a PSI
            "drift_confirmed": True,  # REAL signal: ADWIN confirmed a rising-edge change
            "severity": "unknown",  # magnitude unquantified; router decides ticket policy
            "adwin_mean_error": adwin_mean_error,
            "model": self._model,
            "n_updates": self._n_updates,
            "drift_count": self._drift_count,
        }
        try:
            subscriber.handle("drift_detected", payload)
        except Exception:
            logger.debug("anomaly publish failed", exc_info=True)

        # W3 (2026-05-18): mirror to PgEventBus so cross-process replayers
        # and the sibyl_events audit trail see drift, not just the
        # in-process subscriber. Best-effort — None bus is the silent
        # default in unit tests and dashboard-only deployments.
        try:
            from sibyl.learning.pg_event_bus import get_pg_event_bus
        except Exception:
            return
        bus = get_pg_event_bus()
        if bus is None:
            return
        try:
            bus.publish_anomaly(
                anomaly_type="drift_detected",
                payload=payload,
                domain=domain,
            )
        except Exception:
            logger.debug("pg event bus anomaly publish failed", exc_info=True)

    # -- Properties -------------------------------------------------------

    @property
    def is_drifting(self) -> bool:
        return self._is_drifting

    @property
    def scale_factor(self) -> float:
        return self._scale_factor if self._is_drifting else 1.0

    @property
    def drift_count(self) -> int:
        return self._drift_count

    @property
    def n_updates(self) -> int:
        return self._n_updates

    # -- Persistence ------------------------------------------------------

    @property
    def non_drift_streak(self) -> int:
        return self._non_drift_streak

    def save(self, path: Path) -> None:
        data = {
            "delta": self._delta,
            "scale_factor": self._scale_factor,
            "is_drifting": self._is_drifting,
            "drift_count": self._drift_count,
            "n_updates": self._n_updates,
            "non_drift_streak": self._non_drift_streak,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> CalibrationDriftDetector:
        data = json.loads(path.read_text())
        detector = cls(
            delta=data["delta"],
            scale_factor=data["scale_factor"],
        )
        detector._is_drifting = data.get("is_drifting", False)
        detector._drift_count = data.get("drift_count", 0)
        detector._n_updates = data.get("n_updates", 0)
        detector._non_drift_streak = data.get("non_drift_streak", 0)
        return detector
