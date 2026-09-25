"""M2's member clause must not be satisfiable by a control (2026-08-17).

Wave 3's `control_1n` is frozen at 6 rows and cannot recover: its control is a
date-INTERSECTION across all members, one member's NAV went non-positive on
2026-07-16, and the returns writer correctly refuses a non-positive base. §9
amendment #1 authorized a Wave-3b successor whose control writes a DISTINCT
file, `control_1n_w3b.jsonl`.

WHAT THIS FILE DOES *NOT* TEST, so the next reader is not misled: M2 does not
yet select the successor's control. An earlier revision selected it by FILE
PRESENCE, and a 7-leg panel review (#1871) proved that forgeable and
regressive — 30 arbitrary lines plus any invented member filename produced
PASS, and `[ -n "$w3b" ]` is true for "0" so a zero-row successor SUPPRESSED a
Wave-3 control that would otherwise have passed. The correct selector is a
filed campaign record, which lands with §9 amendment #2 (itself blocked on
having a producer that trades). These tests cover the part that IS fixed.

They drive the SHIPPED shell through a fake `ssh` on PATH, because a Python
re-implementation of the awk/grep would pass while the shell stayed broken.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"


def _fake_remote(tmp_path: Path, listing: str) -> Path:
    """A stub `ssh` answering the M2 listing; everything else shrugs.

    The scorecard shells out for several remote checks; only M2's listing needs
    to be realistic, so the others get empty output and become SKIP/FAIL rows
    we do not assert on.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    ssh = bindir / "ssh"
    ssh.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *options_sleeve_returns* ]]; then\n'
        f"  cat <<'EOF'\n{listing}\nEOF\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n"
    )
    ssh.chmod(0o755)
    return bindir


_MEASURED = re.compile(r"Diagnostic only, not a verdict: ((?:PASS|FAIL|WARN|SKIP) — .*)$")


def _m2_row(tmp_path: Path, listing: str) -> str:
    """M2's own measurement, from its row.

    Since #2318, M2 is bound to the `options` domain, which has no R1–R4
    instrument, so its row reads VOID and carries the measurement only as a
    labelled diagnostic. Assert that, then return just the measured part, so
    the checks below cannot be satisfied by the VOID row's own wording.
    """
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
            assert line.split()[1] == "VOID", line
            measured = _MEASURED.search(line)
            assert measured, line
            return measured.group(1)
    raise AssertionError(f"no M2 row in scorecard output:\n{out}")


def test_the_successor_control_is_not_counted_as_a_member(tmp_path: Path) -> None:
    """A control is a yardstick, never a Family-A member.

    Counting `control_1n_w3b` as one would let a control satisfy M2's own
    ">=1 member at the floor" clause — the gate would pass on a campaign with
    no qualifying members at all.
    """
    listing = "\n".join(
        [
            "control_1n.jsonl 35",  # control at floor
            "control_1n_w3b.jsonl 40",  # successor control, also at floor
            "ocaml_iron_condor.jsonl 5",  # the ONLY member, far below floor
            "benchmark_putwrite.jsonl 600",
        ]
    )
    row = _m2_row(tmp_path, listing)
    assert row.startswith("FAIL — "), f"a control satisfied M2's own member clause: {row}"
    assert "0/1" in row, row


def test_benchmark_is_also_excluded_from_the_member_count(tmp_path: Path) -> None:
    """The pre-existing reserved-name rule, pinned alongside its new sibling:
    a long `benchmark_putwrite` history must not satisfy the member clause."""
    listing = "\n".join(
        [
            "control_1n.jsonl 35",
            "benchmark_putwrite.jsonl 600",
            "ocaml_iron_condor.jsonl 4",
        ]
    )
    row = _m2_row(tmp_path, listing)
    assert row.startswith("FAIL — "), row
    assert "0/1" in row, row


def test_a_real_member_at_the_floor_passes(tmp_path: Path) -> None:
    """The gate must still be satisfiable — the exclusions tighten the member
    clause, they do not make it unreachable."""
    listing = "\n".join(
        [
            "control_1n.jsonl 35",
            "control_1n_w3b.jsonl 40",
            "ocaml_iron_condor.jsonl 33",
            "benchmark_putwrite.jsonl 600",
        ]
    )
    row = _m2_row(tmp_path, listing)
    assert row.startswith("PASS — "), row


def test_the_row_names_the_campaign_it_measured(tmp_path: Path) -> None:
    """A green or red M2 must never be ambiguous about which family it read.
    Today that is always Wave 3, and it says FROZEN so nobody reads a stale
    6/30 as a live measurement."""
    listing = "\n".join(["control_1n.jsonl 6", "ocaml_iron_condor.jsonl 27"])
    row = _m2_row(tmp_path, listing)
    assert "wave-3" in row and "FROZEN" in row, row
