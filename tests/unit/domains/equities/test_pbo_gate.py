"""The equities PBO promotion gate must FAIL CLOSED on absent evidence.

``compute_pbo`` writes ``pbo`` / ``pbo_n_splits`` / ``pbo_gate_passed``
into ``models/<id>/metrics.json``. The gate previously read

    if pbo is not None and pbo >= 0.50: FAIL
    else:                               PASS

so a CPCV run that produced no scorable folds (``pbo=None``) was recorded
as ``pbo_gate_passed=True`` — a pass manufactured from zero evidence.
"""

from __future__ import annotations

from sibyl.domains.equities.trainer import PBO_GATE_THRESHOLD, evaluate_pbo_gate


class TestEvaluatePBOGate:
    def test_absent_pbo_fails_closed(self) -> None:
        passed, reason = evaluate_pbo_gate(None, 0)
        assert passed is False
        assert "no evidence" in reason

    def test_too_few_splits_fails_closed_even_with_a_perfect_pbo(self) -> None:
        passed, reason = evaluate_pbo_gate(0.0, 2)
        assert passed is False
        assert "no evidence" in reason

    def test_measured_zero_pbo_passes(self) -> None:
        """Over-correction guard: a real 0.0 over real folds is a genuine pass."""
        passed, reason = evaluate_pbo_gate(0.0, 15)
        assert passed is True
        assert "0.000" in reason

    def test_measured_low_pbo_passes(self) -> None:
        passed, _ = evaluate_pbo_gate(0.30, 15)
        assert passed is True

    def test_pbo_at_threshold_fails(self) -> None:
        passed, reason = evaluate_pbo_gate(PBO_GATE_THRESHOLD, 15)
        assert passed is False
        assert "no evidence" not in reason

    def test_high_pbo_fails(self) -> None:
        passed, reason = evaluate_pbo_gate(0.9, 15)
        assert passed is False
        assert "0.900" in reason
