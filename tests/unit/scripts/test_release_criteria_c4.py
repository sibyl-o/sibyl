"""TM1: what ``check_c4`` reads from the v1.0 release clock (ADR-006 §C4).

The clock's C4 streak cannot be measured: a book checkpoint carries no trip time. The route
now says so (``days`` null) instead of a free 7 of 7, and ``check_c4`` reports that as a
named SKIP, never a PASS. An active halt is still a FAIL, and a measured streak (an
operator's ``c4_reset_at``) is still read.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"


def _c4(clock: dict | None, *, p1c: str = "0") -> tuple[str, str]:
    """check_c4 alone, sourced, with 0 open P1-C issues and the portal answering ``clock``."""
    answer = "" if clock is None else json.dumps(clock)
    snippet = (
        f"count_open_label_issues() {{ echo {p1c}; }}\n"
        f"remote_portal_get() {{ printf '%s' {answer!r}; }}\n"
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
    )
    assert done.returncode == 0, done.stderr
    status, _, detail = done.stdout.strip().splitlines()[-1].partition("|")
    return status, detail


def test_an_unmeasured_streak_is_a_named_skip_never_a_pass() -> None:
    status, detail = _c4({"c4": {"days": None, "ready": None, "any_halt_active": False}})
    assert status == "SKIP"
    assert "not measured" in detail and "no trip time" in detail


def test_an_active_halt_is_a_fail() -> None:
    status, detail = _c4({"c4": {"days": 0, "ready": False, "any_halt_active": True}})
    assert status == "FAIL" and "ACTIVE" in detail


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ({"c4": {"days": 7, "ready": True, "any_halt_active": False}}, "PASS"),
        ({"c4": {"days": 3, "ready": False, "any_halt_active": False}}, "FAIL"),
    ],
    ids=["operator-anchor-ready", "operator-anchor-short"],
)
def test_a_measured_streak_is_still_read(clock: dict, expected: str) -> None:
    """Controls: an operator's c4_reset_at makes the streak measured; it is graded as before."""
    assert _c4(clock)[0] == expected


def test_open_p1c_issues_fail_before_the_clock_is_read() -> None:
    status, detail = _c4(None, p1c="2")
    assert status == "FAIL" and "2 open P1-C" in detail
