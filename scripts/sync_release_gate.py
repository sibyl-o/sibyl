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


class RungNotFoundError(RuntimeError):
    """The Release Ladder project has no `Release Gate: <rung>` item yet."""


def sync_gate_status(
    owner: str,
    project_title: str,
    rung: str,
    results: list[CriterionResult],
    dry_run: bool = False,
) -> str:
    """Compute the aggregate status for `rung` and push it to its tracking
    issue's Project fields + post the full criteria table as a comment.

    Returns the aggregate status (synced, or that WOULD be synced if
    dry_run). Raises RungNotFoundError if no `Release Gate: <rung>` item
    exists in the named project yet (run scripts/setup_gh_dashboard.py
    first).
    """
    status = aggregate_gate_status(results)
    detail_lines = "\n".join(f"{r.gate}  {r.status}  {r.detail}" for r in results)
    item_title = f"Release Gate: {rung}"

    project = gh_lib.find_project_by_title(owner, project_title)
    item = None
    if project is not None:
        item = gh_lib.find_item_by_content_title(owner, project["number"], item_title)
    if project is None or item is None:
        raise RungNotFoundError(
            f"no '{item_title}' item in project '{project_title}' for owner "
            f"'{owner}' — run scripts/setup_gh_dashboard.py first"
        )

    if dry_run:
        return status

    gate_field = gh_lib.find_field_by_name(owner, project["number"], "Gate Status")
    detail_field = gh_lib.find_field_by_name(owner, project["number"], "Criteria Detail")
    synced_field = gh_lib.find_field_by_name(owner, project["number"], "Last Synced")
    option_id = next(
        o["id"] for o in gate_field["options"] if o["name"] == status
    )

    gh_lib.run_gh(
        [
            "project",
            "item-edit",
            "--id",
            item["id"],
            "--project-id",
            project["id"],
            "--field-id",
            gate_field["id"],
            "--single-select-option-id",
            option_id,
        ]
    )
    gh_lib.run_gh(
        [
            "project",
            "item-edit",
            "--id",
            item["id"],
            "--project-id",
            project["id"],
            "--field-id",
            detail_field["id"],
            "--text",
            detail_lines,
        ]
    )
    import datetime

    today = datetime.date.today().isoformat()
    gh_lib.run_gh(
        [
            "project",
            "item-edit",
            "--id",
            item["id"],
            "--project-id",
            project["id"],
            "--field-id",
            synced_field["id"],
            "--date",
            today,
        ]
    )
    gh_lib.run_gh(
        [
            "issue",
            "comment",
            item["content"]["url"],
            "--body",
            f"Gate status: {status}\n\n{detail_lines}",
        ]
    )
    return status


_EMPTY_PARSE_DETAIL = (
    "verify_release_criteria.sh produced no parseable criteria rows "
    "(script may have crashed before emitting output, or stdin was empty) "
    "— check the workflow run log"
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rung", required=True, help='e.g. "v1.1"')
    parser.add_argument("--owner", default="sibyl-o")
    parser.add_argument("--project-title", default="Release Ladder")
    parser.add_argument(
        "--dry-run", action="store_true", help="parse + aggregate only, no gh calls"
    )
    args = parser.parse_args(argv)

    text = sys.stdin.read()
    results = parse_criteria_output(text)
    if not results:
        # Reaching main() at all means this rung HAS a scorecard (only v1.1
        # is ever invoked today) — so zero parsed rows means the sync itself
        # failed, not "no scorecard yet" (that's aggregate_gate_status([])'s
        # PENDING meaning, used only by setup_gh_dashboard.py's initial seed).
        # Spec §4 failure mode: never let a broken sync look like a stale
        # PASS/FAIL — report SKIP with a diagnostic instead.
        results = [CriterionResult("SYNC", "SKIP", _EMPTY_PARSE_DETAIL)]

    try:
        status = sync_gate_status(
            args.owner, args.project_title, args.rung, results, dry_run=args.dry_run
        )
    except RungNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except gh_lib.GhCommandError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"{args.rung}: {status}" + (" (dry-run)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
