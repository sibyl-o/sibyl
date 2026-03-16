"""Tests for supervisor autonomy gates."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.supervisor.autonomy_gates import (
    ACT_CONFIRM,
    AUTONOMOUS,
    LEVEL_NAMES,
    OBSERVE,
    RECOMMEND,
    AutonomyGateConfig,
    AutonomyState,
    GateEvaluator,
)


@pytest.fixture
def evaluator() -> GateEvaluator:
    return GateEvaluator()


def _make_interventions(n: int, success_rate: float) -> list[dict]:
    n_success = int(n * success_rate)
    results: list[dict] = []
    for i in range(n):
        outcome = "improved" if i < n_success else "worsened"
        results.append({"outcome": outcome, "domain": "crypto"})
    return results


def _hours_ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


class TestAutonomyGateConfig:
    def test_defaults(self):
        cfg = AutonomyGateConfig()
        assert cfg.global_max_level == ACT_CONFIRM
        assert cfg.min_interventions_for_autonomous == 30
        assert cfg.crisis_regime_max_level == RECOMMEND

    def test_frozen(self):
        cfg = AutonomyGateConfig()
        with pytest.raises(AttributeError):
            cfg.global_max_level = 3  # type: ignore[misc]


class TestAutonomyState:
    def test_can_act(self):
        state = AutonomyState(
            level=ACT_CONFIRM,
            level_name="act-confirm",
            reason="test",
            success_rate=0.7,
            n_interventions=20,
            n_successful=14,
            hours_active=200.0,
            health_ok=True,
            crisis_mode=False,
        )
        assert state.can_act is True

    def test_cannot_act_observe(self):
        state = AutonomyState(
            level=OBSERVE,
            level_name="observe",
            reason="test",
            success_rate=0.0,
            n_interventions=0,
            n_successful=0,
            hours_active=0.0,
            health_ok=True,
            crisis_mode=False,
        )
        assert state.can_act is False

    def test_is_autonomous(self):
        state = AutonomyState(
            level=AUTONOMOUS,
            level_name="autonomous",
            reason="test",
            success_rate=0.8,
            n_interventions=35,
            n_successful=28,
            hours_active=800.0,
            health_ok=True,
            crisis_mode=False,
        )
        assert state.is_autonomous is True


class TestObserveLevel:
    def test_no_interventions(self, evaluator):
        state = evaluator.evaluate([])
        assert state.level == OBSERVE
        assert state.level_name == "observe"

    def test_too_few_interventions(self, evaluator):
        interventions = _make_interventions(3, 1.0)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(48),
        )
        assert state.level == OBSERVE

    def test_pending_interventions_ignored(self, evaluator):
        interventions = [{"outcome": "pending"}] * 20
        state = evaluator.evaluate(interventions)
        assert state.level == OBSERVE


class TestRecommendLevel:
    def test_meets_recommend_criteria(self, evaluator):
        interventions = _make_interventions(8, 0.75)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(48),
        )
        assert state.level == RECOMMEND

    def test_insufficient_success_rate(self, evaluator):
        interventions = _make_interventions(10, 0.30)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(48),
        )
        assert state.level == OBSERVE

    def test_insufficient_maturity(self, evaluator):
        interventions = _make_interventions(10, 0.80)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(12),
        )
        assert state.level == OBSERVE


class TestActConfirmLevel:
    def test_meets_act_confirm_criteria(self, evaluator):
        interventions = _make_interventions(20, 0.75)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(200),
        )
        assert state.level == ACT_CONFIRM

    def test_global_cap(self):
        cfg = AutonomyGateConfig(global_max_level=RECOMMEND)
        evaluator = GateEvaluator(cfg)
        interventions = _make_interventions(40, 0.90)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(800),
        )
        assert state.level == RECOMMEND


class TestAutonomousLevel:
    def test_meets_autonomous_criteria(self):
        cfg = AutonomyGateConfig(global_max_level=AUTONOMOUS)
        evaluator = GateEvaluator(cfg)
        interventions = _make_interventions(35, 0.80)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(800),
        )
        assert state.level == AUTONOMOUS

    def test_capped_by_global_max(self, evaluator):
        """Default global_max = ACT_CONFIRM -> never autonomous."""
        interventions = _make_interventions(40, 0.90)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(800),
        )
        assert state.level <= ACT_CONFIRM


class TestHealthChecks:
    def test_high_calibration_drift_downgrades(self, evaluator):
        interventions = _make_interventions(20, 0.75)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(200),
            calibration_drift=0.15,
        )
        assert state.level == OBSERVE
        assert state.health_ok is False

    def test_accuracy_degradation_downgrades(self, evaluator):
        interventions = _make_interventions(20, 0.75)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(200),
            accuracy_delta=-0.10,
        )
        assert state.level == OBSERVE
        assert state.health_ok is False

    def test_healthy_metrics_pass(self, evaluator):
        interventions = _make_interventions(20, 0.75)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(200),
            calibration_drift=0.05,
            accuracy_delta=-0.01,
        )
        assert state.health_ok is True
        assert state.level == ACT_CONFIRM


class TestCrisisRegime:
    def test_crisis_caps_level(self, evaluator):
        interventions = _make_interventions(20, 0.80)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(200),
            crisis_regime=True,
        )
        assert state.level == RECOMMEND
        assert state.crisis_mode is True

    def test_crisis_with_custom_cap(self):
        cfg = AutonomyGateConfig(crisis_regime_max_level=OBSERVE)
        evaluator = GateEvaluator(cfg)
        interventions = _make_interventions(20, 0.80)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(200),
            crisis_regime=True,
        )
        assert state.level == OBSERVE


class TestEdgeCases:
    def test_mixed_outcomes(self, evaluator):
        interventions = [
            {"outcome": "improved"},
            {"outcome": "worsened"},
            {"outcome": "neutral"},
            {"outcome": "pending"},
            {"outcome": "improved"},
            {"outcome": "improved"},
            {"outcome": "improved"},
            {"outcome": "improved"},
        ]
        state = evaluator.evaluate(
            interventions,
            first_intervention_time=_hours_ago(48),
        )
        # 7 resolved (5 improved + 1 worsened + 1 neutral, pending excluded)
        assert state.n_interventions == 7
        assert state.n_successful == 5

    def test_no_first_intervention_time(self, evaluator):
        interventions = _make_interventions(10, 0.80)
        state = evaluator.evaluate(interventions)
        assert state.hours_active == 0.0
        assert state.level == OBSERVE  # hours_active < min_hours

    def test_invalid_timestamp(self, evaluator):
        interventions = _make_interventions(10, 0.80)
        state = evaluator.evaluate(
            interventions,
            first_intervention_time="not-a-date",
        )
        assert state.hours_active == 0.0

    def test_level_names_complete(self):
        assert len(LEVEL_NAMES) == 4
        assert LEVEL_NAMES[OBSERVE] == "observe"
        assert LEVEL_NAMES[RECOMMEND] == "recommend"
        assert LEVEL_NAMES[ACT_CONFIRM] == "act-confirm"
        assert LEVEL_NAMES[AUTONOMOUS] == "autonomous"
