#!/usr/bin/env python3
"""Daily doctor digest — run the probes, render them where a human will look.

Built because nfl stopped producing predictions on 2026-07-08 and nobody noticed
for seven weeks. The detector already existed and already said so: LedgerProbe
reports "3 of 7 domains have 0 settled rows". It had never been scheduled and
nothing rendered it. The gap was consumption, not detection.

EXIT CODES. This preserves the doctor CLI's own mapping (WARN=1, CRITICAL=2,
ERROR=3) rather than the house contract in ``monitoring/exit_contract.py``
(0 clean / 42 detected / 1 broken). The two DISAGREE: a doctor CRITICAL exits 2,
which the house contract reads as a getopt usage error, and a WARN exits 1,
which it reads as the script having broken. That divergence is recorded here
deliberately rather than papered over, because silently remapping would make the
unit's failure mode a lie in the other direction. The unit below is configured
for the codes this script actually emits.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from sibyl.doctor.digest import render_digest, worst_severity

#: every probe expected to report. A probe absent from a run is NAMED in the
#: digest rather than omitted — an unrun check and a passing check must never
#: render the same way.
EXPECTED_PROBES = ("units", "capacity", "ledger", "parity")

ARTIFACT_DIR = Path("data/doctor")


def main() -> int:
    # invoke the CLI app in-process-adjacent rather than by console-script name:
    # the script must work when run by absolute path from a systemd unit, where
    # the venv's bin/ is not necessarily on PATH.
    proc = subprocess.run(
        [sys.executable, "-c", "from sibyl.cli import app; app()", "doctor", "run", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        results = json.loads(proc.stdout)
    except json.JSONDecodeError:
        # The probes could not even be read. That is an ERROR, not a pass: an
        # unreadable instrument cannot rule anything out.
        print("ERROR — doctor produced no parseable JSON", file=sys.stderr)
        print(proc.stdout[-2000:], file=sys.stderr)
        print(proc.stderr[-2000:], file=sys.stderr)
        return 3

    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = render_digest(results, expected_probes=EXPECTED_PROBES, header=f"  as of {stamp}")
    print(digest)

    try:
        ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
        (ARTIFACT_DIR / "latest.json").write_text(json.dumps(results, indent=1))
        (ARTIFACT_DIR / "latest.txt").write_text(digest + "\n")
    except OSError as exc:  # artifact is a convenience; the digest already printed
        print(f"(could not write artifact: {exc})", file=sys.stderr)

    worst = worst_severity(
        [str(p.get("severity")) for p in results]
        + (
            ["ERROR"]
            if any(n not in {str(p.get("probe")) for p in results} for n in EXPECTED_PROBES)
            else []
        )
    )
    return {"OK": 0, "NOTE": 0, "WARN": 1, "CRITICAL": 2, "ERROR": 3}[worst]


if __name__ == "__main__":
    raise SystemExit(main())
