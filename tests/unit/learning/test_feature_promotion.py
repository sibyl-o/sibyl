"""Unit tests for the auto-promotion rule.

Pure-function tests for ``evaluate_promotion`` — the FeatureStore
wiring is tested separately in test_feature_store.py.
"""

from __future__ import annotations

import pytest

from sibyl.learning.feature_promotion import (
    PromotionConfig,
    PromotionEvidence,
    evaluate_promotion,
)


def _ev(
    *,
    retrain_id: str = "r1",
    shap: float = 0.10,
    p50: float = 0.05,
    p10: float = 0.01,
    psi: float = 0.05,
    ic: float = 0.005,
) -> PromotionEvidence:
    return PromotionEvidence(
        retrain_id=retrain_id,
        shap_importance=shap,
        shap_p50_of_active=p50,
        shap_p10_of_active=p10,
        psi_drift_30d=psi,
        backtest_ic_delta=ic,
    )


# ---------------------------------------------------------------------------
# No-evidence + insufficient-streak branches
# ---------------------------------------------------------------------------


class TestNoEvidence:
    def test_empty_history_returns_hold(self) -> None:
        decision = evaluate_promotion("cand_x", [])
        assert decision.action == "hold"
        assert decision.reason == "no_evidence"
        assert decision.evidence_count == 0


class TestInsufficientStreak:
    def test_one_promote_pass_holds(self) -> None:
        history = [_ev(retrain_id="r1")]
        decision = evaluate_promotion("cand_x", history)
        assert decision.action == "hold"
        assert decision.consecutive_passes == 1

    def test_one_deprecate_pass_holds(self) -> None:
        # SHAP below P10
        history = [_ev(retrain_id="r1", shap=0.005, p10=0.01)]
        decision = evaluate_promotion("cand_x", history)
        assert decision.action == "hold"

    def test_streak_broken_by_failed_pass(self) -> None:
        # PSI fails on the latest pass — promote streak is 0 from that.
        history = [
            _ev(retrain_id="r1", shap=0.10, p50=0.05, psi=0.05, ic=0.01),
            _ev(retrain_id="r2", shap=0.10, p50=0.05, psi=0.05, ic=0.01),
            _ev(retrain_id="r3", shap=0.10, p50=0.05, psi=0.20, ic=0.01),
        ]
        decision = evaluate_promotion("cand_x", history)
        assert decision.action == "hold"
        assert decision.consecutive_passes == 0


# ---------------------------------------------------------------------------
# Promotion rule
# ---------------------------------------------------------------------------


class TestPromote:
    def test_two_consecutive_passes_promote(self) -> None:
        history = [
            _ev(retrain_id="r1", shap=0.10, p50=0.05, psi=0.05, ic=0.01),
            _ev(retrain_id="r2", shap=0.10, p50=0.05, psi=0.05, ic=0.01),
        ]
        decision = evaluate_promotion("cand_x", history)
        assert decision.action == "promote"
        assert "adopted" in decision.tag_changes
        assert decision.consecutive_passes == 2
        assert "shap_above_p50" in decision.reason

    def test_promote_requires_all_three_conditions(self) -> None:
        # Fails if PSI too high
        history = [
            _ev(retrain_id="r1", shap=0.10, p50=0.05, psi=0.20, ic=0.01),
            _ev(retrain_id="r2", shap=0.10, p50=0.05, psi=0.20, ic=0.01),
        ]
        assert evaluate_promotion("cand_x", history).action == "hold"

        # Fails if IC delta zero
        history = [
            _ev(retrain_id="r1", shap=0.10, p50=0.05, psi=0.05, ic=0.0),
            _ev(retrain_id="r2", shap=0.10, p50=0.05, psi=0.05, ic=0.0),
        ]
        assert evaluate_promotion("cand_x", history).action == "hold"

        # Fails if SHAP not above P50
        history = [
            _ev(retrain_id="r1", shap=0.04, p50=0.05, psi=0.05, ic=0.01),
            _ev(retrain_id="r2", shap=0.04, p50=0.05, psi=0.05, ic=0.01),
        ]
        assert evaluate_promotion("cand_x", history).action == "hold"

    def test_promote_with_three_passes_still_promotes(self) -> None:
        history = [_ev(retrain_id=f"r{i}") for i in range(3)]
        decision = evaluate_promotion("cand_x", history)
        assert decision.action == "promote"
        assert decision.consecutive_passes == 3


# ---------------------------------------------------------------------------
# Deprecation rule
# ---------------------------------------------------------------------------


class TestDeprecate:
    def test_two_consecutive_low_shap_deprecates(self) -> None:
        history = [
            _ev(retrain_id="r1", shap=0.005, p10=0.01),
            _ev(retrain_id="r2", shap=0.005, p10=0.01),
        ]
        decision = evaluate_promotion("cand_x", history)
        assert decision.action == "deprecate"
        assert "deprecated" in decision.tag_changes

    def test_one_low_one_recovered_no_deprecate(self) -> None:
        history = [
            _ev(retrain_id="r1", shap=0.005, p10=0.01),
            _ev(retrain_id="r2", shap=0.05, p10=0.01),  # recovered above P10
        ]
        decision = evaluate_promotion("cand_x", history)
        assert decision.action == "hold"


# ---------------------------------------------------------------------------
# Sticky terminal states
# ---------------------------------------------------------------------------


class TestTerminalStates:
    def test_already_adopted_holds(self) -> None:
        history = [_ev(retrain_id=f"r{i}", shap=0.005, p10=0.01) for i in range(2)]
        decision = evaluate_promotion(
            "cand_x", history, current_tags=["candidate", "llm", "adopted"]
        )
        assert decision.action == "hold"
        assert decision.reason == "terminal_state"

    def test_already_deprecated_holds(self) -> None:
        history = [_ev(retrain_id=f"r{i}") for i in range(3)]
        decision = evaluate_promotion("cand_x", history, current_tags=["candidate", "deprecated"])
        assert decision.action == "hold"


# ---------------------------------------------------------------------------
# Idempotent re-runs (dedup by retrain_id)
# ---------------------------------------------------------------------------


class TestRetrainIdDedup:
    def test_same_retrain_id_counted_once(self) -> None:
        # Caller submits same retrain twice — should still be 1 pass.
        history = [
            _ev(retrain_id="r1"),
            _ev(retrain_id="r1"),
        ]
        decision = evaluate_promotion("cand_x", history)
        assert decision.action == "hold"  # Only 1 unique pass
        assert decision.consecutive_passes == 1


# ---------------------------------------------------------------------------
# Custom thresholds
# ---------------------------------------------------------------------------


class TestCustomConfig:
    def test_three_consecutive_required(self) -> None:
        cfg = PromotionConfig(consecutive_passes_required=3)
        history = [_ev(retrain_id=f"r{i}") for i in range(2)]
        assert evaluate_promotion("cand_x", history, config=cfg).action == "hold"

        history = [_ev(retrain_id=f"r{i}") for i in range(3)]
        assert evaluate_promotion("cand_x", history, config=cfg).action == "promote"

    def test_stricter_psi_limit(self) -> None:
        cfg = PromotionConfig(psi_drift_limit=0.05)
        # Default-passing PSI=0.05 would now fail (limit is strict <0.05)
        history = [
            _ev(retrain_id="r1", shap=0.10, p50=0.05, psi=0.06, ic=0.01),
            _ev(retrain_id="r2", shap=0.10, p50=0.05, psi=0.06, ic=0.01),
        ]
        assert evaluate_promotion("cand_x", history, config=cfg).action == "hold"


# ---------------------------------------------------------------------------
# Decision contains last_evidence
# ---------------------------------------------------------------------------


class TestDecisionShape:
    def test_last_evidence_attached(self) -> None:
        last = _ev(retrain_id="latest", shap=0.99)
        decision = evaluate_promotion("cand_x", [_ev(), last])
        assert decision.last_evidence is last

    def test_decision_is_frozen(self) -> None:
        decision = evaluate_promotion("cand_x", [])
        with pytest.raises(Exception):
            decision.action = "promote"  # type: ignore[misc]
