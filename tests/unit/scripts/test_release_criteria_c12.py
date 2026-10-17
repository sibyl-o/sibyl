"""INC, round 2 (SHOULD): check_c12 tells an unreachable halts route from one that answered but
could not read the halts (it fails closed: count null, INC)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"


def _c12(body: str) -> tuple[str, str]:
    """check_c12 alone, sourced, with the portal answering ``body`` (in the environment) and
    the model probe answering one shadow model."""
    snippet = (
        "remote_portal_get() { printf '%s' \"$C12_BODY\"; }\n"
        "remote_with_env() { echo 1; }\n"
        "USE_REMOTE=1\n"
        "check_c12\n"
        'printf "%s|%s\\n" "${STATUSES[0]}" "${DETAILS[0]}"\n'
    )
    done = subprocess.run(
        ["bash", "-c", f'source "$0"\n{snippet}', str(_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(_REPO),
        env={**os.environ, "C12_BODY": body},
    )
    assert done.returncode == 0, done.stderr
    status, _, detail = done.stdout.strip().splitlines()[-1].partition("|")
    return status, detail


@pytest.mark.parametrize(
    ("body", "says"),
    [
        ("", "unreachable"),
        (
            json.dumps({"halts": [], "count": None, "available": False, "error": "x"}),
            "halts unreadable (count null)",
        ),
    ],
    ids=["unreachable", "unreadable"],
)
def test_an_unread_halt_count_is_a_named_skip(body: str, says: str) -> None:
    status, detail = _c12(body)
    assert status == "SKIP" and says in detail


def test_a_read_halt_count_goes_on_to_the_model_probe() -> None:
    """The control: a definite count is not skipped at the halts step."""
    status, detail = _c12(json.dumps({"halts": [], "count": 0}))
    assert "halts unreadable" not in detail and "unreachable" not in detail
