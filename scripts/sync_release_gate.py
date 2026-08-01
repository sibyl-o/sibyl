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
  2 — usage error / rung not found in the Release Ladder project / a required
      Project field or field option is missing (both are setup problems —
      re-run scripts/setup_gh_dashboard.py)
"""

from __future__ import annotations

import argparse
import datetime
import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _gh_project_lib as gh_lib  # noqa: E402

# Criterion labels are NOT all `M<n>`. The v1.1 scorecard's M7 check
# (verify_release_criteria.sh::check_m7) delegates to check_c8/check_c10/
# check_c11, which `record` their rows under their ORIGINAL C-labels — so real
# `--v11` output is `M1 M2 M3 M4 M5 M6 C8 C10 C11 M8 M9` (11 rows, no literal
# `M7` row). An `M\d+`-only regex silently dropped C8/C10/C11, which could
# report a dashboard PASS while the script itself exited NOT READY on a C-row
# FAIL. Accept any uppercase-letter-prefixed criterion label.
_ROW_RE = re.compile(r"^([A-Z]+\d+)\s+(PASS|FAIL|WARN|SKIP)\s+(.*)$")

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


# A GH Projects v2 TEXT column rejects any value over 1024 UTF-8 BYTES with an
# opaque `GraphQL: Column value must be a valid value for text column`.
# Measured against the live API 2026-08-01: 1024 ASCII bytes accepted / 1025
# rejected; 341 em-dashes (1023 bytes) accepted / 342 (1026 bytes) rejected —
# so the cap counts BYTES, not characters. The real `--v11 --remote gmk`
# criteria table is 1055 chars / 1065 bytes, i.e. ALREADY over the cap: an
# unclipped write aborts the sync mid-flight, leaving Gate Status updated but
# Criteria Detail + Last Synced stale and no comment posted.
_TEXT_FIELD_MAX_BYTES = 1024
_TRUNCATION_MARKER = (
    "[clipped to the 1024-byte GH Projects text cap - full table in the issue comment]"
)


def _fit_text_field(results: list[CriterionResult], detail_lines: str) -> str:
    """Clip the criteria table to what a Projects v2 TEXT column accepts.

    Degrades in signal order, so what survives is what a gate dashboard is
    for — the red rows:

    1. Fits already → verbatim (the common case for shorter scorecards).
    2. Over cap → keep every non-PASS row verbatim, collapse the PASS rows to
       one `PASS: M3, C8, ...` line. A passing criterion's detail text is the
       least decision-relevant content on the board, and the collapsed line
       still names every gate that passed, so nothing disappears silently.
    3. Still over cap → hard byte-truncate with an explicit marker.

    The issue COMMENT always carries the full untruncated table, so no
    information is lost overall — only the at-a-glance field is condensed.
    """
    if len(detail_lines.encode()) <= _TEXT_FIELD_MAX_BYTES:
        return detail_lines

    kept = [f"{r.gate}  {r.status}  {r.detail}" for r in results if r.status != "PASS"]
    passed = [r.gate for r in results if r.status == "PASS"]
    if passed:
        kept.append(f"PASS: {', '.join(passed)}")
    collapsed = "\n".join(kept)
    if len(collapsed.encode()) <= _TEXT_FIELD_MAX_BYTES:
        return collapsed

    budget = max(_TEXT_FIELD_MAX_BYTES - len(_TRUNCATION_MARKER.encode()) - 1, 0)
    # errors="ignore" drops a partial trailing multi-byte sequence rather than
    # emitting invalid UTF-8.
    head = collapsed.encode()[:budget].decode(errors="ignore").rstrip()
    return f"{head}\n{_TRUNCATION_MARKER}"


def _normalize(text: str) -> str:
    """Whitespace-insensitive form for change detection.

    The round-trip through `gh project item-edit --text` → GraphQL → `gh
    project item-list` is not guaranteed to preserve trailing spaces or the
    final newline, and a spurious difference there would defeat the whole
    point of the check. Compare on line-stripped content instead.
    """
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def _gate_changed(item: dict, status: str, field_detail: str) -> bool:
    """True if `status`/`field_detail` differ from the item's CURRENT fields.

    Reads the values `gh project item-list` already returned inline with the
    item (no extra API call). Compares against the CLIPPED field text, since
    that is what was stored and can be read back; a change confined to a PASS
    row's detail text (collapsed away by _fit_text_field) therefore doesn't
    trigger a comment — deliberate, that's the lowest-signal change there is.
    Every status flip and every non-PASS row edit still does.

    Fails OPEN — an unreadable/absent current value counts as changed, so the
    failure mode is one redundant comment, never a swallowed gate flip.
    """
    current_status = gh_lib.item_field_value(item, "Gate Status")
    current_detail = gh_lib.item_field_value(item, "Criteria Detail")
    if current_status is None or current_detail is None:
        return True
    if not isinstance(current_status, str) or not isinstance(current_detail, str):
        return True
    return current_status != status or _normalize(current_detail) != _normalize(field_detail)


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
    # Two renderings: the full table goes in the comment (no practical size
    # limit); a clipped one goes in the Project TEXT field (hard 1024-byte cap).
    detail_lines = "\n".join(f"{r.gate}  {r.status}  {r.detail}" for r in results)
    field_detail = _fit_text_field(results, detail_lines)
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

    gate_field = gh_lib.require_field(owner, project["number"], "Gate Status")
    detail_field = gh_lib.require_field(owner, project["number"], "Criteria Detail")
    synced_field = gh_lib.require_field(owner, project["number"], "Last Synced")
    option_id = gh_lib.option_id_for(gate_field, status)

    # Flood control: the fields are ALWAYS refreshed (Last Synced must move so
    # a stale board is visible as stale), but the issue COMMENT — which is
    # additive history, not current state — is only posted when the gate
    # actually changed. Nightly cron + push triggers otherwise bury the one
    # comment that matters (a criterion flipping) under identical daily noise.
    changed = _gate_changed(item, status, field_detail)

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
            field_detail,
        ]
    )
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
    if changed:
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
    except gh_lib.GhLookupError as exc:
        # The Release Ladder project exists but is missing a field/option the
        # sync writes — a setup problem (re-run scripts/setup_gh_dashboard.py),
        # same class as "rung not found", so same exit code.
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except gh_lib.GhCommandError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"{args.rung}: {status}" + (" (dry-run)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
