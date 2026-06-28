"""ADR-021 P0-F: genuine drift fires a HYPOTHESIS ticket through the REAL path.

PR #1112 correctly removed a fabricated ``psi=0.31`` but, as a side effect,
``anomaly_router.drift_route`` then dropped both ADWIN-based drift channels (no
numeric PSI ⇒ ``None``), so genuine drift produced NO research ticket. This
restores firing WITHOUT fabricating a magnitude: each detector carries the REAL
signal it measured (``drift_confirmed=True`` — a Hoeffding-bounded ADWIN rising
edge / a multi-criteria feature retirement) and the router enqueues on it.

These tests drive the REAL detectors through the REAL
``AnomalyToTicketSubscriber`` and the REAL ``route_anomaly`` (the router is NOT
mocked) into a fake research queue, and assert:

  * a genuine drift event → exactly one HYPOTHESIS ticket;
  * a non-drift (stable) stream → no ticket;
  * NO fabricated magnitude is ever emitted (psi stays None; never 0.31).
"""

from __future__ import annotations

import random
from datetime import UTC, datetime

import numpy as np

from sibyl.learning.anomaly_to_ticket import (
    AnomalyToTicketSubscriber,
    reset_subscriber,
    set_subscriber,
)
from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.learning.online_feature_selection import (
    OnlineFeatureSelector,
    OnlineFeatureSelectorConfig,
    reset_online_selector,
    set_online_selector,
)
from sibyl.learning.settlement_bus import SettlementEvent


class _FakeQueue:
    """Captures (kind, payload) for each enqueue — stands in for ResearchQueue."""

    def __init__(self) -> None:
        self.tickets: list[tuple[str, dict]] = []

    def enqueue(self, kind, payload, *, caused_by_lesson_id=None):  # noqa: ANN001
        self.tickets.append((kind, dict(payload)))
        return len(self.tickets)


class _FakeDedup:
    """No PG — returns None so the subscriber uses deterministic in-memory dedup."""

    def is_recently_seen(self, key, window_s):  # noqa: ANN001
        return None

    def count_in_window(self, window_s):  # noqa: ANN001
        return None

    def record(self, **kw):  # noqa: ANN003
        return None


def _real_subscriber(tmp_path) -> tuple[AnomalyToTicketSubscriber, _FakeQueue]:
    """A REAL AnomalyToTicketSubscriber (real route_anomaly) with a fake queue."""
    queue = _FakeQueue()
    sub = AnomalyToTicketSubscriber(
        queue=queue,
        dedup_store=_FakeDedup(),
        state_path=str(tmp_path / "anomaly_state.json"),
        daily_cap=50,
    )
    return sub, queue


def _event(predicted_prob: float = 0.65, outcome: bool = True) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-01",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=500,
        side="YES",
        domain="crypto",
        settled_at=datetime.now(UTC),
    )


class TestCalibrationDriftToTicket:
    def test_genuine_drift_fires_one_hypothesis_ticket(self, tmp_path) -> None:
        sub, queue = _real_subscriber(tmp_path)
        set_subscriber(sub)
        try:
            detector = CalibrationDriftDetector(delta=0.01)
            # 100 well-calibrated then 100 wildly-off → ADWIN rising edge.
            for _ in range(100):
                detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
            for _ in range(100):
                detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
            assert detector.is_drifting
            assert len(queue.tickets) == 1
            kind, payload = queue.tickets[0]
            assert kind == "HYPOTHESIS"
            assert payload["origin"] == "feature_drift"
            assert payload["feature"] == "calibration_error"
            assert payload["domain"] == "crypto"
            assert payload["drift_confirmed"] is True
            # No fabricated magnitude: psi is None, the REAL magnitude is carried.
            assert payload["psi"] is None
            assert payload["psi"] != 0.31
            assert "adwin_mean_error" in payload
        finally:
            reset_subscriber()

    def test_stable_stream_fires_no_ticket(self, tmp_path) -> None:
        sub, queue = _real_subscriber(tmp_path)
        set_subscriber(sub)
        try:
            detector = CalibrationDriftDetector(delta=0.002)
            rng = random.Random(42)
            for _ in range(200):
                outcome = rng.random() < 0.65
                detector.on_settlement(_event(predicted_prob=0.65, outcome=outcome))
            assert not detector.is_drifting
            assert queue.tickets == []
        finally:
            reset_subscriber()


class TestFeatureRetirementToTicket:
    def test_retirement_fires_one_hypothesis_ticket(self, tmp_path) -> None:
        sub, queue = _real_subscriber(tmp_path)
        set_subscriber(sub)
        reset_online_selector()
        try:
            cfg = OnlineFeatureSelectorConfig(
                delta=0.5,
                shap_window=10,
                min_importance_threshold=0.05,
                retirement_cooldown_settlements=0,
            )
            sel = OnlineFeatureSelector(config=cfg)
            set_online_selector(sel)
            names = ["ok_feat", "decay_feat"]
            for _ in range(30):
                sel.update_shap_values(np.array([0.5, 0.5]), names)
            for _ in range(300):
                sel.update_shap_values(np.array([0.5, 0.0001]), names)

            sel.on_settlement(_event())  # carries domain="crypto"
            assert "decay_feat" in sel.retired_features
            assert len(queue.tickets) == 1
            kind, payload = queue.tickets[0]
            assert kind == "HYPOTHESIS"
            assert payload["origin"] == "feature_drift"
            assert payload["feature"] == "decay_feat"
            assert payload["domain"] == "crypto"
            assert payload["drift_confirmed"] is True
            # No fabricated magnitude.
            assert payload["psi"] is None
            assert payload["psi"] != 0.31
            assert payload["mean_importance"] is not None
        finally:
            reset_subscriber()
            reset_online_selector()


class TestNoFabricatedMagnitude:
    """Neither detector's emitted payload nor the routed ticket ever carries a
    fabricated magnitude — psi is the honest None sentinel, never 0.31."""

    def test_detector_payloads_emit_no_fake_psi(self, tmp_path) -> None:
        captured: list[dict] = []

        class _Capture:
            def handle(self, event_type, payload):  # noqa: ANN001
                captured.append(dict(payload))
                return 1

        set_subscriber(_Capture())  # type: ignore[arg-type]
        try:
            detector = CalibrationDriftDetector(delta=0.01)
            for _ in range(100):
                detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
            for _ in range(100):
                detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
            assert captured, "detector should have published a drift event"
            for payload in captured:
                assert payload["psi"] is None
                assert payload["psi"] != 0.31
                assert payload.get("drift_confirmed") is True
        finally:
            reset_subscriber()
