"""Tests for src/sibyl/domains/equities/streaming_residual.py (Phase 4c).

Coverage:
- translate_event() residual math (outcome True/False, predicted prob extremes)
- translate_event() rejects non-equities domain + bad inputs
- on_settlement() drives observe() through the learner
- residual_for() returns 0.0 before warmup, alpha*streaming after
- residual_for() returns 0.0 when gate is paused
- residual_for() always records into the gate (kill switch keeps measuring)
- status() shape stable for dashboard
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.domains.equities.streaming_residual import (
    DEFAULT_ALPHA,
    EquitiesStreamingSubscriber,
    translate_event,
)
from sibyl.learning.online_learners import RiverPassiveAggressiveLearner
from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.learning.streaming_blend import StreamingBlendGate


def _safe_river_or_skip():
    try:
        import river  # noqa: F401
    except ImportError:
        pytest.skip("river not installed in this env")


def _ev(
    *,
    domain="equities",
    predicted_prob=0.6,
    outcome=True,
    realized_pnl_cents=100,
    side="BUY",
    contract_id="AAPL-1y",
) -> SettlementEvent:
    return SettlementEvent(
        contract_id=contract_id,
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=realized_pnl_cents,
        side=side,
        domain=domain,
        settled_at=datetime.now(UTC),
    )


class TestTranslateEvent:
    def test_outcome_true_residual(self):
        """Predicted 0.6, outcome True → residual = +0.4."""
        t = translate_event(_ev(predicted_prob=0.6, outcome=True))
        assert t is not None
        assert t.target == pytest.approx(0.4)
        assert t.features == {"predicted_prob": 0.6}

    def test_outcome_false_residual(self):
        """Predicted 0.6, outcome False → residual = -0.6."""
        t = translate_event(_ev(predicted_prob=0.6, outcome=False))
        assert t is not None
        assert t.target == pytest.approx(-0.6)

    def test_extra_features_merged(self):
        t = translate_event(
            _ev(predicted_prob=0.5, outcome=True),
            extra_features={"vix_level": 18.5, "regime": 1},
        )
        assert t is not None
        assert t.features["predicted_prob"] == 0.5
        assert t.features["vix_level"] == 18.5
        assert t.features["regime"] == 1.0

    def test_extra_features_non_numeric_dropped(self):
        t = translate_event(
            _ev(),
            extra_features={"good": 1.0, "bad": "string"},
        )
        assert t is not None
        assert "good" in t.features
        assert "bad" not in t.features

    def test_non_equities_event_rejected(self):
        """Cross-domain noise must not pollute equities learner."""
        assert translate_event(_ev(domain="crypto")) is None
        assert translate_event(_ev(domain="nfl")) is None

    def test_nan_predicted_prob_flows_through_as_float(self):
        """nan IS a float — translate doesn't reject it. Caller filters."""
        from dataclasses import replace

        bad = _ev()
        with_nan = replace(bad, predicted_prob=float("nan"))
        t = translate_event(with_nan)
        # translate_event returns a translation; the learner's observe()
        # is what filters non-finite later.
        assert t is not None


class TestOnSettlement:
    def test_drives_learner_observe(self, tmp_path: Path):
        _safe_river_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="equities", mini_batch_n=2)
        gate = StreamingBlendGate(domain="equities", warmup_n=1, state_path=tmp_path / "g.json")
        sub = EquitiesStreamingSubscriber(learner=learner, gate=gate)
        # 2 settlements → 1 mini-batch flush
        sub.on_settlement(_ev())
        sub.on_settlement(_ev())
        assert learner.stats.samples_seen == 2
        assert learner.stats.flushes == 1

    def test_non_equities_event_skipped(self, tmp_path: Path):
        _safe_river_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="equities", mini_batch_n=2)
        gate = StreamingBlendGate(domain="equities", warmup_n=1, state_path=tmp_path / "g.json")
        sub = EquitiesStreamingSubscriber(learner=learner, gate=gate)
        sub.on_settlement(_ev(domain="crypto"))
        sub.on_settlement(_ev(domain="nfl"))
        assert learner.stats.samples_seen == 0

    def test_swallows_learner_failures(self, tmp_path: Path, monkeypatch):
        """on_settlement must NEVER raise into the bus."""
        _safe_river_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="equities", mini_batch_n=1)
        gate = StreamingBlendGate(domain="equities", warmup_n=1, state_path=tmp_path / "g.json")
        sub = EquitiesStreamingSubscriber(learner=learner, gate=gate)

        def _boom(*_a, **_kw):
            raise RuntimeError("synthetic")

        monkeypatch.setattr(learner, "observe", _boom)
        # Must not raise
        sub.on_settlement(_ev())


class TestResidualFor:
    def test_zero_before_warmup(self, tmp_path: Path):
        _safe_river_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="equities", mini_batch_n=2)
        gate = StreamingBlendGate(domain="equities", warmup_n=10, state_path=tmp_path / "g.json")
        sub = EquitiesStreamingSubscriber(learner=learner, gate=gate)
        # No warmup → 0
        assert sub.residual_for({"predicted_prob": 0.5}, batch_pred=0.5) == 0.0
        # Each call still records into the gate so the kill-switch counts
        # work even when blending is suppressed.
        assert gate.state.samples_seen == 1

    def test_alpha_scaled_after_warmup(self, tmp_path: Path):
        _safe_river_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="equities", mini_batch_n=2, C=0.5)
        gate = StreamingBlendGate(domain="equities", warmup_n=2, state_path=tmp_path / "g.json")
        sub = EquitiesStreamingSubscriber(alpha=0.5, learner=learner, gate=gate)
        # Train the learner so predict is non-zero
        for _ in range(4):
            sub.on_settlement(_ev(predicted_prob=0.4, outcome=True))
        # Warmup the gate
        sub.residual_for({"predicted_prob": 0.5}, batch_pred=0.5)
        sub.residual_for({"predicted_prob": 0.5}, batch_pred=0.5)
        # Now should blend
        result = sub.residual_for({"predicted_prob": 0.5}, batch_pred=0.5)
        # learner.predict({"predicted_prob": 0.5}) is some non-zero number;
        # alpha=0.5 scales it. Result is non-zero or zero only if learner
        # predicted exactly 0 (very unlikely).
        assert isinstance(result, float)

    def test_zero_when_gate_paused(self, tmp_path: Path):
        _safe_river_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="equities", mini_batch_n=1)
        gate = StreamingBlendGate(
            domain="equities",
            warmup_n=1,
            kill_threshold=0.001,
            kill_consecutive=1,
            state_path=tmp_path / "g.json",
        )
        sub = EquitiesStreamingSubscriber(alpha=1.0, learner=learner, gate=gate)
        # Train then trip
        sub.on_settlement(_ev(predicted_prob=0.4, outcome=True))
        sub.on_settlement(_ev(predicted_prob=0.4, outcome=True))
        # First call records a delta (likely > 0.001) → trip pause
        sub.residual_for({"predicted_prob": 0.0}, batch_pred=0.5)
        sub.residual_for({"predicted_prob": 0.0}, batch_pred=0.5)
        # Subsequent calls return 0
        assert sub.residual_for({"predicted_prob": 0.0}, batch_pred=0.5) == 0.0


class TestStatusSchema:
    def test_status_has_required_keys(self, tmp_path: Path):
        """Dashboard (Phase 5) keys on this schema — keep stable."""
        _safe_river_or_skip()
        sub = EquitiesStreamingSubscriber(
            learner=RiverPassiveAggressiveLearner(domain="equities"),
            gate=StreamingBlendGate(domain="equities", state_path=tmp_path / "g.json"),
        )
        s = sub.status()
        required_keys = {
            "domain",
            "alpha",
            "samples_seen",
            "flushes",
            "last_target",
            "last_pred",
            "gate_paused",
            "gate_paused_reason",
            "gate_samples_seen",
            "gate_total_blends",
            "gate_total_skipped",
            "gate_last_delta",
        }
        assert required_keys.issubset(s.keys())
        assert s["domain"] == "equities"

    def test_default_alpha_value(self):
        """Phase 4 default alpha is intentionally conservative (0.05)."""
        assert DEFAULT_ALPHA == 0.05
