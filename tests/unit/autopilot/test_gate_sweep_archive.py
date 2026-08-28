"""tests/unit/autopilot/test_gate_sweep_archive.py — rejections are evidence.

`gate_sweep` exists specifically to surface live-gate rejections — its own
docstring preserves the first real output "because rejections are evidence" —
and until now it had zero production callers and wrote nothing, so those
verdicts survived only as source comments.

`sweep()` stays read-only by construction; archiving lives in a separate
function so that property is preserved and still asserted by test_gate_sweep.py.
"""

from __future__ import annotations

import pytest

from sibyl.autopilot.gate_sweep import GateResult, archive_sweep


def _result(**over) -> GateResult:
    kwargs = {
        "domain": "crypto",
        "challenger_id": "crypto_v17",
        "challenger_version": 1,
        "verdict": "fail_superiority",
        "passed": False,
        "pre_registered": True,
        "n_matched": 1050,
        "reason": "delta below margin",
        "error": None,
    }
    kwargs.update(over)
    return GateResult(**kwargs)


def _capture():
    written: list[dict] = []

    def _record(_db, **kw):
        written.append(kw)
        return len(written)

    return written, _record


def test_archives_one_row_per_result():
    written, rec = _capture()
    n = archive_sweep(object(), [_result(), _result(challenger_id="crypto_v18")], _record=rec)
    assert n == 2
    assert len(written) == 2


def test_a_failing_verdict_is_recorded_as_FAIL():
    written, rec = _capture()
    archive_sweep(object(), [_result(verdict="fail_superiority")], _record=rec)
    assert written[0]["outcome"] == "FAIL"
    assert written[0]["stage"] == "live_gate"
    assert written[0]["reason_code"] == "fail_superiority"


def test_an_unregistered_trial_is_INSUFFICIENT_not_FAIL():
    """"The trial was never registered" must not be archived as "it lost"."""
    written, rec = _capture()
    archive_sweep(
        object(),
        [_result(verdict="insufficient_no_pre_registration", pre_registered=False)],
        _record=rec,
    )
    assert written[0]["outcome"] == "INSUFFICIENT"


def test_a_raised_gate_is_INSUFFICIENT_never_FAIL():
    """"The checker died" must never read as "the challenger lost"."""
    written, rec = _capture()
    archive_sweep(
        object(),
        [_result(verdict=None, error="boom", pre_registered=None, n_matched=None)],
        _record=rec,
    )
    assert written[0]["outcome"] == "INSUFFICIENT"
    assert written[0]["reason_code"] == "gate_raised"


def test_a_real_pass_is_recorded_as_PASS():
    written, rec = _capture()
    archive_sweep(
        object(),
        [_result(verdict="pass_superiority", passed=True, pre_registered=True)],
        _record=rec,
    )
    assert written[0]["outcome"] == "PASS"


def test_a_pass_without_pre_registration_is_not_recorded_as_PASS():
    """actionable requires pre-registration; an unregistered 'pass' is not one."""
    written, rec = _capture()
    archive_sweep(
        object(),
        [_result(verdict="pass_superiority", passed=True, pre_registered=False)],
        _record=rec,
    )
    assert written[0]["outcome"] != "PASS"


def test_archive_is_fail_soft():
    def boom(_db, **kw):
        raise RuntimeError("db down")

    assert archive_sweep(object(), [_result()], _record=boom) == 0


def test_idempotency_key_is_stable_and_distinct():
    written, rec = _capture()
    archive_sweep(
        object(), [_result(), _result(challenger_id="crypto_v18")], _record=rec
    )
    keys = [w["idempotency_key"] for w in written]
    assert len(set(keys)) == 2

    again, rec2 = _capture()
    archive_sweep(object(), [_result()], _record=rec2)
    assert again[0]["idempotency_key"] == keys[0]


def test_sweep_itself_still_writes_nothing():
    """The read-only property of sweep() must survive this change."""
    import inspect

    from sibyl.autopilot import gate_sweep

    src = inspect.getsource(gate_sweep.sweep)
    assert "record_verdict" not in src
    assert "archive_sweep" not in src
