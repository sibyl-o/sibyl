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
