#!/usr/bin/env python3
"""Lint: daemon-style systemd services must use Restart=always.

The 2026-05-13 multi-domain outage's root cause (postmortem §Component 3)
was ``ibgateway.service`` using ``Restart=on-failure`` while the service's
normal exit code was 0 — a clean disconnect looked like a clean exit, so
systemd never restarted it. Same shape would bite any long-lived daemon
that exits 0 on a recoverable error.

This script reads every ``deploy/systemd-user/*.service`` and
``deploy/systemd/*.service`` and refuses to pass if a unit with
``Type=simple``, ``Type=notify``, or ``Type=forking`` has
``Restart=on-failure`` without an exemption comment.

Exemption: add ``# allow-restart-on-failure: <reason>`` immediately
above the ``Restart=`` line.

Tier-2 audit follow-up (2026-05-21). Wire into workflow-lint to keep
the policy from drifting.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

DAEMON_TYPES = {"simple", "notify", "forking"}


def check_unit(path: Path) -> list[str]:
    """Return list of policy violations for one unit file."""
    text = path.read_text(encoding="utf-8")
    # Type=
    m = re.search(r"^Type=(\S+)", text, re.MULTILINE)
    type_ = m.group(1) if m else "simple"  # systemd default
    if type_ not in DAEMON_TYPES:
        return []
    # Restart=on-failure?
    if not re.search(r"^Restart=on-failure\s*$", text, re.MULTILINE):
        return []
    # Look for exemption comment immediately above the Restart= line.
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "Restart=on-failure" and i > 0:
            prev = lines[i - 1].strip()
            if prev.startswith("# allow-restart-on-failure:"):
                return []  # explicit exemption
    return [
        f"{path}: Type={type_} daemon with Restart=on-failure (postmortem 2026-05-13 §C3); "
        "switch to Restart=always or add `# allow-restart-on-failure: <reason>` "
        "above the directive."
    ]


def main(argv: list[str]) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    units = list((repo_root / "deploy" / "systemd-user").glob("*.service")) + list(
        (repo_root / "deploy" / "systemd").glob("*.service")
    )
    if not units:
        print("check-restart-policy: no unit files found (deploy/systemd-user, deploy/systemd)")
        return 0

    violations: list[str] = []
    for unit in sorted(units):
        violations.extend(check_unit(unit))

    if violations:
        print("check-restart-policy: violations:", file=sys.stderr)
        for v in violations:
            print(f"  {v}", file=sys.stderr)
        print("", file=sys.stderr)
        print(
            "Fix: either change Restart=on-failure → Restart=always, OR "
            "annotate the directive with an exemption comment:",
            file=sys.stderr,
        )
        print("  # allow-restart-on-failure: <reason>", file=sys.stderr)
        print("  Restart=on-failure", file=sys.stderr)
        return 1

    print(f"check-restart-policy: {len(units)} unit file(s) clean ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
