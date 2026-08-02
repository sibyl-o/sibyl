"""Tests for autopilot.overfitting_gate (PBO + DSR)."""

from __future__ import annotations

from sibyl.autopilot.overfitting_gate import (
    check_overfitting,
    deflated_sharpe_ratio,
    probability_backtest_overfitting,
)


class TestPBO:
    """The PBO helper is informational only (not used for gating).
    These tests verify it returns finite values in the expected range,
    not specific numeric outcomes — the canonical LdP PBO requires a
    multi-strategy matrix that we don't have at single-candidate
    promotion time."""

    def test_returns_finite_value_in_unit_interval(self) -> None:
        sharpes = [2.0, 0.0, 2.0, 0.0, 2.0, 0.0, 2.0, 0.0]
        pbo = probability_backtest_overfitting(sharpes)
        assert pbo is not None
        assert 0.0 <= pbo <= 1.0

    def test_fewer_than_4_folds_returns_none(self) -> None:
        for n in range(4):
            assert probability_backtest_overfitting([0.5] * n) is None

    def test_large_n_uses_sampling(self) -> None:
        """N > 16 falls into sampling branch; should still return a
        finite PBO."""
        sharpes = [float(i) / 20 for i in range(20)]
        pbo = probability_backtest_overfitting(sharpes)
        assert pbo is not None
        assert 0.0 <= pbo <= 1.0


class TestDSR:
    def test_high_sharpe_low_trials_passes(self) -> None:
        """Sharpe of 2.0 over 252 obs with 1 trial → DSR very close to 1."""
        dsr = deflated_sharpe_ratio(sample_sharpe=2.0, n_observations=252, n_trials=1)
        assert dsr is not None
        assert dsr > 0.9

    def test_high_sharpe_many_trials_drops(self) -> None:
        """Same Sharpe over 1000 trials should be heavily deflated."""
        dsr_1 = deflated_sharpe_ratio(sample_sharpe=2.0, n_observations=252, n_trials=1)
        dsr_1000 = deflated_sharpe_ratio(sample_sharpe=2.0, n_observations=252, n_trials=1000)
        assert dsr_1 is not None and dsr_1000 is not None
        assert dsr_1000 < dsr_1

    def test_zero_sharpe_low_dsr(self) -> None:
        dsr = deflated_sharpe_ratio(sample_sharpe=0.0, n_observations=252, n_trials=10)
        assert dsr is not None
        assert dsr < 0.5

    def test_degenerate_inputs_return_none(self) -> None:
        assert deflated_sharpe_ratio(0.5, n_observations=1, n_trials=10) is None
        assert deflated_sharpe_ratio(0.5, n_observations=10, n_trials=0) is None


class TestCheckOverfitting:
    def test_no_inputs_passes_with_skip_reason(self) -> None:
        decision = check_overfitting(cand_metrics={})
        assert decision.pass_ is True
        assert decision.pbo is None
        assert decision.dsr is None
        assert "unavailable" in decision.reason

    def test_pbo_reported_but_does_not_block(self) -> None:
        """PBO is informational — even a 'high' PBO doesn't fail the gate
        because canonical PBO needs a strategy matrix we don't have."""
        decision = check_overfitting(
            cand_metrics={
                "cpcv_fold_sharpes": [-1.0, -1.0, -1.0, -1.0, 1.0, 1.0, 1.0, 1.0],
            },
        )
        assert decision.pbo is not None  # Computed
        assert "PBO" in decision.reason  # Reported
        assert "informational" in decision.reason  # Not gating
        assert decision.pass_ is True  # No DSR inputs → DSR sub-gate passes

    def test_dsr_failure_blocks(self) -> None:
        decision = check_overfitting(
            cand_metrics={
                "sharpe": 0.0,
                "n_observations": 252,
                "n_trials": 100,
            },
            dsr_threshold=0.5,
        )
        assert decision.dsr is not None
        # Sharpe=0 with 100 trials → DSR << 0.5
        assert decision.pass_ is False
        assert "DSR" in decision.reason

    def test_strong_dsr_passes(self) -> None:
        decision = check_overfitting(
            cand_metrics={
                "sharpe": 2.5,
                "n_observations": 252,
                "n_trials": 5,
            },
        )
        assert decision.pass_ is True
        assert decision.dsr is not None
        assert decision.dsr > 0.5

    def test_partial_inputs_only_evaluates_provided_gates(self) -> None:
        """Only DSR inputs supplied → PBO sub-gate is skipped (passes)."""
        decision = check_overfitting(
            cand_metrics={
                "sharpe": 2.0,
                "n_observations": 252,
                "n_trials": 1,
            },
        )
        assert decision.pbo is None
        assert decision.dsr is not None
        assert decision.pass_ is True


class TestFailClosed:
    """ADR-021 P0c: with require_dsr_inputs the gate must REJECT a
    candidate it cannot deflate, instead of auto-passing."""

    def test_missing_all_inputs_fails_closed(self) -> None:
        decision = check_overfitting(cand_metrics={}, require_dsr_inputs=True)
        assert decision.pass_ is False
        assert decision.dsr is None
        assert "fail-closed" in decision.reason

    def test_missing_n_trials_fails_closed(self) -> None:
        decision = check_overfitting(
            cand_metrics={"sharpe": 2.0, "n_observations": 252},
            require_dsr_inputs=True,
        )
        assert decision.pass_ is False
        assert "fail-closed" in decision.reason

    def test_missing_n_observations_fails_closed(self) -> None:
        decision = check_overfitting(
            cand_metrics={"sharpe": 2.0, "n_trials": 1},
            require_dsr_inputs=True,
        )
        assert decision.pass_ is False

    def test_zero_observations_fails_closed(self) -> None:
        """A degenerate (no-data) backtest → n_observations 0 → DSR None → REJECT."""
        decision = check_overfitting(
            cand_metrics={"sharpe": 2.0, "n_observations": 0, "n_trials": 1},
            require_dsr_inputs=True,
        )
        assert decision.pass_ is False
        assert decision.dsr is None
        assert "fail-closed" in decision.reason

    def test_zero_trials_fails_closed(self) -> None:
        decision = check_overfitting(
            cand_metrics={"sharpe": 2.0, "n_observations": 252, "n_trials": 0},
            require_dsr_inputs=True,
        )
        assert decision.pass_ is False

    def test_non_numeric_inputs_fail_closed(self) -> None:
        decision = check_overfitting(
            cand_metrics={"sharpe": "n/a", "n_observations": 252, "n_trials": 1},
            require_dsr_inputs=True,
        )
        assert decision.pass_ is False

    def test_valid_inputs_decide_on_merit_pass(self) -> None:
        """Fail-closed flag set, but real inputs present → DSR decides; strong → pass."""
        decision = check_overfitting(
            cand_metrics={"sharpe": 2.5, "n_observations": 252, "n_trials": 5},
            require_dsr_inputs=True,
        )
        assert decision.pass_ is True
        assert decision.dsr is not None and decision.dsr > 0.5

    def test_valid_inputs_decide_on_merit_fail(self) -> None:
        """Fail-closed flag set, real inputs present → DSR decides; weak → fail."""
        decision = check_overfitting(
            cand_metrics={"sharpe": 0.0, "n_observations": 252, "n_trials": 50},
            require_dsr_inputs=True,
        )
        assert decision.pass_ is False
        assert decision.dsr is not None and decision.dsr < 0.5
        assert "DSR" in decision.reason

    def test_default_off_preserves_auto_skip(self) -> None:
        """Without the flag, missing inputs still skip the sub-gate (backwards compat)."""
        decision = check_overfitting(cand_metrics={})
        assert decision.pass_ is True


class TestPBOGating:
    """ADR-021 P0c: PBO is promoted to a hard gate when n_trials > 1."""

    def test_high_pbo_blocks_when_multiple_trials(self) -> None:
        decision = check_overfitting(
            cand_metrics={
                "sharpe": 3.0,
                "n_observations": 252,
                "n_trials": 20,
                "pbo": 0.8,
                "pbo_n_splits": 15,
            },
        )
        # Strong Sharpe passes DSR, but PBO 0.8 >= 0.5 with n_trials>1 → REJECT.
        assert decision.dsr is not None and decision.dsr > 0.5
        assert decision.pass_ is False
        assert "PBO" in decision.reason and "overfit" in decision.reason

    def test_low_pbo_passes_when_multiple_trials(self) -> None:
        decision = check_overfitting(
            cand_metrics={
                "sharpe": 3.0,
                "n_observations": 252,
                "n_trials": 20,
                "pbo": 0.1,
                "pbo_n_splits": 15,
            },
        )
        assert decision.pass_ is True
        assert "PBO 0.100 < 0.5" in decision.reason

    def test_high_pbo_informational_when_single_trial(self) -> None:
        """n_trials == 1 → PBO stays informational even if high (no selection matrix)."""
        decision = check_overfitting(
            cand_metrics={
                "sharpe": 3.0,
                "n_observations": 252,
                "n_trials": 1,
                "pbo": 0.9,
            },
        )
        assert decision.pass_ is True
        assert "informational" in decision.reason

    def test_direct_pbo_preferred_over_fold_sharpes(self) -> None:
        """A directly-supplied real CPCV pbo is used instead of the proxy."""
        decision = check_overfitting(
            cand_metrics={
                "pbo": 0.42,
                "cpcv_fold_sharpes": [1.0, 1.0, 1.0, 1.0, -1.0, -1.0, -1.0, -1.0],
            },
        )
        assert decision.pbo == 0.42


class TestVacuousPBOFailsClosed:
    """A PBO with no folds behind it is NOT a passing PBO.

    ``CPCVSplitter`` used to return ``0.0`` — the strongest possible
    overfit certificate — from a run in which *zero* folds were scorable.
    Artifacts carrying that value are already on disk, so the gate must
    reject on the ``pbo_n_splits`` witness rather than trust the number.
    """

    _BASE = {"sharpe": 3.0, "n_observations": 252, "n_trials": 20}

    def test_perfect_pbo_from_zero_splits_rejected(self) -> None:
        decision = check_overfitting(cand_metrics={**self._BASE, "pbo": 0.0, "pbo_n_splits": 0})
        assert decision.pass_ is False
        assert "fail-closed" in decision.reason

    def test_pbo_from_too_few_splits_rejected(self) -> None:
        decision = check_overfitting(cand_metrics={**self._BASE, "pbo": 0.0, "pbo_n_splits": 3})
        assert decision.pass_ is False
        assert "fail-closed" in decision.reason

    def test_null_pbo_rejected(self) -> None:
        """The new insufficient-data signal: ``"pbo": null`` in metrics.json."""
        decision = check_overfitting(cand_metrics={**self._BASE, "pbo": None})
        assert decision.pass_ is False
        assert "fail-closed" in decision.reason

    def test_pbo_without_witness_rejected(self) -> None:
        """A bare pbo with no split count cannot be distinguished from a vacuous one."""
        decision = check_overfitting(cand_metrics={**self._BASE, "pbo": 0.0})
        assert decision.pass_ is False
        assert "fail-closed" in decision.reason

    def test_zero_split_witness_alone_rejected(self) -> None:
        """``_read_metrics_json`` drops a null pbo; the witness must still bite."""
        decision = check_overfitting(cand_metrics={**self._BASE, "pbo_n_splits": 0})
        assert decision.pass_ is False
        assert "fail-closed" in decision.reason

    def test_measured_zero_pbo_still_passes(self) -> None:
        """Guard against over-correction: a REAL 0.0 over real folds passes."""
        decision = check_overfitting(cand_metrics={**self._BASE, "pbo": 0.0, "pbo_n_splits": 15})
        assert decision.pass_ is True
        assert "PBO 0.000 < 0.5" in decision.reason

    def test_vacuous_pbo_is_informational_only_at_single_trial(self) -> None:
        """PBO only hard-gates in the multiple-testing regime; n_trials=1 is unchanged."""
        decision = check_overfitting(
            cand_metrics={
                "sharpe": 3.0,
                "n_observations": 252,
                "n_trials": 1,
                "pbo": 0.0,
                "pbo_n_splits": 0,
            },
        )
        assert decision.pass_ is True
        assert "no evidence" in decision.reason

    def test_fold_sharpe_proxy_is_self_witnessing(self) -> None:
        """The proxy already requires >= 4 folds, so it needs no separate witness."""
        decision = check_overfitting(
            cand_metrics={
                **self._BASE,
                "cpcv_fold_sharpes": [0.4, 0.5, 0.6, 0.7, 0.8, 0.9],
            },
        )
        assert decision.pbo is not None
        assert "fail-closed" not in decision.reason


class TestTrainerPBOVerdictIsConsumed:
    """The trainer-side ``pbo_gate_passed`` verdict must actually gate.

    ``sibyl.domains.equities.trainer.evaluate_pbo_gate`` writes a
    fail-closed ``(passed, reason)`` verdict into the artifact's metrics.
    Until this suite existed nothing read it back — a gate whose verdict
    has no consumer is not a gate.
    """

    _BASE: dict[str, object] = {
        "sharpe": 3.0,
        "n_observations": 252,
        "n_trials": 20,
        "pbo": 0.1,
        "pbo_n_splits": 15,
    }

    def test_false_verdict_blocks_in_hard_gating_regime(self) -> None:
        """A trainer verdict of False rejects even when the raw PBO looks fine."""
        decision = check_overfitting(
            cand_metrics={
                **self._BASE,
                "pbo_gate_passed": False,
                "pbo_gate_reason": "PBO GATE FAILED: 0.700 >= 0.50 over 15 folds",
            },
        )
        assert decision.pass_ is False
        assert "pbo_gate_passed" in decision.reason or "trainer PBO gate" in decision.reason

    def test_false_verdict_survives_float_coercion(self) -> None:
        """``_read_metrics_json`` turns the bool into 0.0 — still a FAIL, not a pass."""
        decision = check_overfitting(cand_metrics={**self._BASE, "pbo_gate_passed": 0.0})
        assert decision.pass_ is False

    def test_missing_verdict_rejected_when_required(self) -> None:
        """Fail-closed: an ABSENT verdict is not a passing verdict."""
        decision = check_overfitting(cand_metrics=dict(self._BASE), require_pbo_verdict=True)
        assert decision.pass_ is False
        assert "pbo_gate_passed" in decision.reason

    def test_uninterpretable_verdict_rejected(self) -> None:
        """A verdict we cannot read is no verdict at all."""
        decision = check_overfitting(
            cand_metrics={**self._BASE, "pbo_gate_passed": "maybe"},
            require_pbo_verdict=True,
        )
        assert decision.pass_ is False

    def test_missing_verdict_is_backwards_compatible_when_not_required(self) -> None:
        """Crypto writes no verdict; without the flag the gate is unchanged."""
        decision = check_overfitting(cand_metrics=dict(self._BASE))
        assert decision.pass_ is True

    def test_passing_verdict_still_promotes(self) -> None:
        """Over-correction guard: a real, measured, PASSING verdict promotes."""
        decision = check_overfitting(
            cand_metrics={
                **self._BASE,
                "pbo_gate_passed": True,
                "pbo_gate_reason": "PBO 0.100 < 0.50 over 15 folds.",
            },
            require_pbo_verdict=True,
        )
        assert decision.pass_ is True

    def test_passing_verdict_survives_float_coercion(self) -> None:
        """``True`` float-coerced to 1.0 must still read as a pass."""
        decision = check_overfitting(
            cand_metrics={**self._BASE, "pbo_gate_passed": 1.0},
            require_pbo_verdict=True,
        )
        assert decision.pass_ is True
