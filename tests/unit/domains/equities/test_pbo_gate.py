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


class TestVerdictKeyContract:
    """The trainer WRITES the verdict; the autopilot gate READS it back.

    The two halves are in different packages and were connected by nothing
    but a pair of hand-typed string literals. Bind them so a rename on one
    side reddens here instead of silently disarming the gate.
    """

    def test_writer_and_reader_agree_on_the_key_names(self) -> None:
        from sibyl.autopilot.overfitting_gate import PBO_VERDICT_KEY, PBO_VERDICT_REASON_KEY
        from sibyl.domains.equities.trainer import (
            PBO_GATE_PASSED_KEY,
            PBO_GATE_REASON_KEY,
        )

        assert PBO_GATE_PASSED_KEY == PBO_VERDICT_KEY
        assert PBO_GATE_REASON_KEY == PBO_VERDICT_REASON_KEY

    def test_trainer_records_the_verdict_under_those_keys(self) -> None:
        """Mirrors the trainer's own write site (trainer.py, ``if cfg.compute_pbo``)."""
        from sibyl.domains.equities.trainer import (
            PBO_GATE_PASSED_KEY,
            PBO_GATE_REASON_KEY,
            evaluate_pbo_gate,
        )

        metrics: dict = {}
        passed, reason = evaluate_pbo_gate(None, 0)
        metrics[PBO_GATE_PASSED_KEY] = passed
        metrics[PBO_GATE_REASON_KEY] = reason

        from sibyl.autopilot.overfitting_gate import pbo_verdict_reason

        blocked = pbo_verdict_reason(metrics, require=True)
        assert blocked is not None
        assert "no evidence" in blocked
