"""M2's control read must follow the LIVE campaign (2026-08-17 re-point).

Wave 3's `control_1n` is frozen at 6 rows and cannot recover: its control is a
date-INTERSECTION across all members, one member's NAV went non-positive on
2026-07-16, and the returns writer correctly refuses a non-positive base. The
§9 amendment of 2026-08-16 authorized the Wave-3b successor, whose control
averages the members evaluable ON EACH DATE and writes a DISTINCT file.

The failure this pins is silent and expensive: if M2 keeps reading the literal
`control_1n.jsonl`, Wave-3b can accrue 30 perfect rows and the gate stays at
6/30 forever — 30 calendar days of real evidence the release gate cannot see.
Nothing would error; the scorecard would simply keep printing FAIL.

These drive the SHIPPED shell (`scripts/verify_release_criteria.sh`) through a
fake `ssh` on PATH, because a Python re-implementation of the awk/grep would
pass while the shell stayed broken.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"


def _fake_remote(tmp_path: Path, listing: str) -> Path:
    """A stub `ssh` that answers the M2 listing and shrugs at everything else.

    The scorecard shells out for every remote check; only M2's listing needs to
    be realistic, so the others get empty output and become SKIP/FAIL rows we
    do not assert on.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    ssh = bindir / "ssh"
    ssh.write_text(
        "#!/usr/bin/env bash\n"
        "# The M2 probe is the only command whose output we model.\n"
        'if [[ "$*" == *options_sleeve_returns* ]]; then\n'
        f"  cat <<'EOF'\n{listing}\nEOF\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n"
    )
    ssh.chmod(0o755)
    return bindir


def _m2_row(tmp_path: Path, listing: str) -> str:
    env = dict(os.environ)
    env["PATH"] = f"{_fake_remote(tmp_path, listing)}:{env['PATH']}"
    proc = subprocess.run(
        ["bash", str(_SCRIPT), "--v11", "--remote", "fakehost"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(_REPO),
    )
    out = proc.stdout + proc.stderr
    for line in out.splitlines():
        if line.strip().startswith("M2"):
            return line
    raise AssertionError(f"no M2 row in scorecard output:\n{out}")


@pytest.mark.parametrize("rows", [30, 45])
def test_m2_reads_the_successor_control_when_it_exists(tmp_path: Path, rows: int) -> None:
    """The whole point: a healthy Wave-3b control must be what M2 scores."""
    listing = "\n".join(
        [
            "control_1n.jsonl 6",  # Wave 3, frozen, unrecoverable
            f"control_1n_w3b.jsonl {rows}",
            "ocaml_iron_condor.jsonl 33",
            "benchmark_putwrite.jsonl 600",
        ]
    )
    row = _m2_row(tmp_path, listing)
    assert "PASS" in row, row
    assert "wave-3b" in row, f"the row must name the campaign it measured: {row}"


def test_m2_falls_back_to_wave3_and_says_so(tmp_path: Path) -> None:
    """Before the successor exists, M2 still reads Wave 3 — and labels it FROZEN
    so a reader is never left guessing which family a verdict came from."""
    listing = "\n".join(
        [
            "control_1n.jsonl 6",
            "ocaml_iron_condor.jsonl 27",
            "benchmark_putwrite.jsonl 600",
        ]
    )
    row = _m2_row(tmp_path, listing)
    assert "FAIL" in row, row
    assert "wave-3" in row and "FROZEN" in row, row


def test_the_successor_control_is_not_counted_as_a_member(tmp_path: Path) -> None:
    """A control is a yardstick, never a Family-A member.

    Counting `control_1n_w3b` as one would let the control satisfy M2's own
    ">=1 member at the floor" clause — the gate would pass on a campaign with
    no members at all.
    """
    listing = "\n".join(
        [
            "control_1n_w3b.jsonl 40",  # control at floor
            "ocaml_iron_condor.jsonl 5",  # the ONLY member, far below floor
            "benchmark_putwrite.jsonl 600",
        ]
    )
    row = _m2_row(tmp_path, listing)
    assert "FAIL" in row, f"a control satisfied its own member clause: {row}"
    assert "0/1" in row, row
