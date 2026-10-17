"""TM1: what ``check_c4`` reads from the v1.0 release clock (ADR-006 §C4).

The clock's C4 streak cannot be measured from checkpoints: a book checkpoint carries no trip
time. The route says so (``days`` null, ``streak_measured`` false) instead of a free 7 of 7,
and ``check_c4`` reports that as a named SKIP, never a PASS. An active halt is a FAIL. Only a
MEASURED streak (an operator's ``c4_reset_at`` with no kill_switch event in PG since) is
graded: PASS needs ``streak_measured`` true, an integer ``days`` ≥ 7 and no halt, so the
pre-TM1 route's body (no ``streak_measured``) can never PASS (round 1, MUST 7).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"


def _c4(clock: dict | str | None, *, p1c: str = "0") -> tuple[str, str]:
    """check_c4 alone, sourced, with 0 open P1-C issues and the portal answering ``clock``
    (a dict as JSON, a str verbatim). The body travels in the environment, never inside
    the bash source, so a quote in it cannot break the stub."""
    answer = "" if clock is None else clock if isinstance(clock, str) else json.dumps(clock)
    snippet = (
        f"count_open_label_issues() {{ echo {p1c}; }}\n"
        "remote_portal_get() { printf '%s' \"$C4_CLOCK\"; }\n"
        "USE_REMOTE=1\n"
        "check_c4\n"
        'printf "%s|%s\\n" "${STATUSES[0]}" "${DETAILS[0]}"\n'
    )
    done = subprocess.run(
        ["bash", "-c", f'source "$0"\n{snippet}', str(_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(_REPO),
        env={**os.environ, "C4_CLOCK": answer},
    )
    assert done.returncode == 0, done.stderr
    status, _, detail = done.stdout.strip().splitlines()[-1].partition("|")
    return status, detail


_UNMEASURED_REASON = "not measured: a book checkpoint carries no trip time"


def _measured(days: object, *, active: object = False) -> dict:
    return {
        "c4": {"days": days, "ready": days == 7, "any_halt_active": active, "streak_measured": True}
    }


def test_an_unmeasured_streak_is_a_named_skip_never_a_pass() -> None:
    status, detail = _c4(
        {
            "c4": {
                "days": None,
                "ready": None,
                "any_halt_active": False,
                "streak_measured": False,
                "reason": _UNMEASURED_REASON,
            }
        }
    )
    assert status == "SKIP"
    assert detail.endswith("halt-streak half not measured: " + _UNMEASURED_REASON)


def test_an_active_halt_is_a_fail() -> None:
    status, detail = _c4({"c4": {"days": 0, "ready": False, "any_halt_active": True}})
    assert status == "FAIL" and "ACTIVE" in detail


@pytest.mark.parametrize(
    "clock",
    [
        # The pre-TM1 route's body on clean books: a free 7 of 7, no streak_measured.
        {
            "c4": {"days": 7, "target_days": 7, "ready": True, "any_halt_active": False},
            "all_ready": True,
        },
        {"c4": {"days": None, "ready": True, "any_halt_active": False}},
        {"c4": {"days": 7, "ready": True, "any_halt_active": False, "streak_measured": False}},
        {"c4": {"days": "7", "ready": True, "any_halt_active": False, "streak_measured": "true"}},
        {"c4": {"days": 7.5, "ready": True, "any_halt_active": False, "streak_measured": True}},
        _measured(7, active=None),
        # One string-typed field at a time, the others well-typed: each alone must not PASS.
        {"c4": {"days": 7, "ready": True, "any_halt_active": False, "streak_measured": "true"}},
        {"c4": {"days": "7", "ready": True, "any_halt_active": False, "streak_measured": True}},
        {"c4": {"days": 7, "ready": True, "any_halt_active": "false", "streak_measured": True}},
    ],
    ids=[
        "pre-tm1-body",
        "days-null-ready",
        "unmeasured-7",
        "strings",
        "days-not-int",
        "active-unknown",
        "measured-string",
        "days-string",
        "active-string",
    ],
)
def test_an_unmeasured_or_malformed_streak_never_passes(clock: dict) -> None:
    """The reviewer's bash drive (round 1, MUST 7): only ``streak_measured`` true, an integer
    ``days`` and ``any_halt_active`` false are graded."""
    assert _c4(clock)[0] == "SKIP"


def test_ready_beside_an_active_halt_is_a_fail() -> None:
    assert _c4(_measured(7, active=True))[0] == "FAIL"


@pytest.mark.parametrize(("days", "expected"), [(7, "PASS"), (8, "PASS"), (6, "FAIL"), (0, "FAIL")])
def test_a_measured_streak_is_graded_at_seven_days(days: int, expected: str) -> None:
    """Both sides of the bound: 7 measured days PASS, 6 FAIL."""
    status, detail = _c4(_measured(days))
    # The PASS/FAIL text carries what "measured" means (round 2, MUST 4).
    assert status == expected and f"{days}/7 days (measured, PG-visible trips)" in detail


def test_a_non_json_answer_is_unparsed_never_a_pass() -> None:
    status, detail = _c4("<html>oops</html>")
    assert status == "SKIP" and "could not parse" in detail


def test_v11_mode_never_runs_check_c4() -> None:
    """The nightly runs --v11: its scorecard (R rows, then M1-M9; M7 re-runs C8/C10/C11) has no
    C4, so this fold changes nothing there. Every check is stubbed to record itself EXCEPT
    check_m7, whose real body runs (round 2, MUST 3): a check_m7 that called check_c4 fails."""
    snippet = (
        "calls=()\n"
        "for f in $(declare -F | awk '{print $3}' | grep -E '^check_' | grep -vx check_m7); do\n"
        '  eval "$f() { calls+=($f); }"\n'
        "done\n"
        "remote_preflight() { :; }; emit_r_rows() { :; }; evaluate_anchor() { :; }\n"
        'run_m() { "$2"; }; record_released_bindings() { :; }; print_scorecard() { :; }\n'
        "V11=1\n"
        "main\n"
        'printf "%s\\n" "${calls[@]}"\n'
    )
    done = subprocess.run(
        ["bash", "-c", f'source "$0"\n{snippet}', str(_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(_REPO),
    )
    assert done.returncode == 0, done.stderr
    calls = done.stdout.split()
    assert "check_c4" not in calls
    assert calls[:4] == ["check_r1", "check_r2", "check_r3", "check_r4"]
    # The real check_m7 ran between M6 and M8, and called exactly C8, C10, C11.
    m7 = calls[calls.index("check_m6") + 1 : calls.index("check_m8")]
    assert m7 == ["check_c8", "check_c10", "check_c11"]
    assert "check_m7" not in calls and calls[-1] == "check_m9"


def test_open_p1c_issues_fail_before_the_clock_is_read() -> None:
    status, detail = _c4(None, p1c="2")
    assert status == "FAIL" and "2 open P1-C" in detail


def test_a_quote_in_the_body_is_read_as_data() -> None:
    """The stub carries the body in the environment: a reason with a quote is not bash."""
    clock = _measured(7)
    clock["c4"]["reason"] = "measured (PG-visible trips) from the operator's anchor; it's fine"
    status, detail = _c4(clock)
    assert status == "PASS" and "7/7 days (measured, PG-visible trips)" in detail
