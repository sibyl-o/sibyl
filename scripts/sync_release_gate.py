"""Sync scripts/verify_release_criteria.sh output into the "Release Ladder"
GH Project's per-rung tracking issue.

Usage::

    scripts/verify_release_criteria.sh --v11 | \\
        uv run python scripts/sync_release_gate.py --rung v1.1

    # dry run — parse + aggregate + print what WOULD be synced, no gh calls
    scripts/verify_release_criteria.sh --v11 | \\
        uv run python scripts/sync_release_gate.py --rung v1.1 --dry-run

Design spec: docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md
(§4 Automation). Aggregation rule (spec §4 step 3): FAIL beats WARN beats SKIP
beats PASS; an empty criteria list (a rung with no scorecard implemented yet,
per spec §6) aggregates to PENDING.

Exit codes:
  0 — synced (or --dry-run completed)
  1 — gh command failed
  2 — usage error / rung not found in the Release Ladder project
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass

sys.path.insert(0, str(__file__.rsplit("/", 1)[0]))
import _gh_project_lib as gh_lib  # noqa: E402

_ROW_RE = re.compile(r"^(M\d+)\s+(PASS|FAIL|WARN|SKIP)\s+(.*)$")

_STATUS_PRIORITY = ["FAIL", "WARN", "SKIP", "PASS"]


@dataclass
class CriterionResult:
    gate: str
    status: str
    detail: str


def parse_criteria_output(text: str) -> list[CriterionResult]:
    """Parse scripts/verify_release_criteria.sh's fixed-width table rows.

    Row format (scripts/verify_release_criteria.sh:726):
    ``printf '%-4s %-5s %s\\n' "$gate" "$status" "$detail"``. Lines that don't
    match (blank lines, the trailing VERDICT line) are silently skipped.
    """
    results = []
    for line in text.splitlines():
        match = _ROW_RE.match(line)
        if match:
            gate, status, detail = match.groups()
            results.append(CriterionResult(gate, status, detail.strip()))
    return results


def aggregate_gate_status(results: list[CriterionResult]) -> str:
    """Roll per-criterion statuses into one rung-level status.

    FAIL > WARN > SKIP > PASS; empty input means no scorecard exists yet
    for this rung (spec §6) — that's PENDING, not PASS.
    """
    if not results:
        return "PENDING"
    statuses = {r.status for r in results}
    for candidate in _STATUS_PRIORITY:
        if candidate in statuses:
            return candidate
    return "PENDING"
