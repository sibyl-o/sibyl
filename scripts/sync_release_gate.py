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

Since #2318 the board status is also capped by the scorecard itself:

* its VERDICT line is a ceiling (READY → PASS, INCOMPLETE → SKIP, NOT READY →
  FAIL), and a missing VERDICT line (truncated or crashed output) caps at SKIP;
* a row-like line inside the criteria table that does not parse caps at SKIP
  and is named on the board, so a label or status nobody anticipated fails
  loud instead of vanishing;
* more than one VERDICT line is ambiguous and caps at SKIP (no line wins), and
  a card missing a row its rung always prints (v1.1: ANCHOR, M1–M6,
  C8/C10/C11, M8, M9) caps at SKIP with a MISSING row naming it;
* only the rows the scorecard itself counts are aggregated: a per-domain
  ADR-026 R row (`R1/weather`) is an input to its `ANCHOR` row, and a `VOID`
  M-row is listed but is neither a pass nor a fail (the VERDICT ceiling carries
  what it means for the rung).

All three are enforced by appending synthetic counted rows (`UNPARSED`,
`VERDICT`), so one aggregation rule covers everything and the board detail
shows why it is capped.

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
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _gh_project_lib as gh_lib  # noqa: E402

# Criterion labels are NOT all `M<n>`. The v1.1 scorecard's M7 check
# (verify_release_criteria.sh::check_m7) delegates to check_c8/check_c10/
# check_c11, which `record` their rows under their ORIGINAL C-labels — so real
# `--v11` output has `C8 C10 C11` rows and no literal `M7` row. An `M\d+`-only
# regex silently dropped C8/C10/C11, which could report a dashboard PASS while
# the script itself exited NOT READY on a C-row FAIL. Since #2318 the table
# also carries per-domain rows (`R1/weather`, `R2d/weather`, `M5/mlb` — the
# scorecard lower-cases a domain to [a-z0-9_]), an `ANCHOR` row, and the
# statuses VOID and NOT INSTRUMENTED. A line the regex still misses is not
# dropped silently any more: see scan_scorecard.
_ROW_RE = re.compile(
    r"^([A-Z][A-Za-z0-9]*(?:/[a-z0-9_]+)?)\s+(PASS|FAIL|WARN|SKIP|VOID|NOT INSTRUMENTED)\s+(.*)$"
)

# The table sits between two rule lines; inside it, besides rows, the script
# prints only blank lines and `▸ ` section headers.
_RULE_RE = re.compile(r"^─{10,}$")
_SECTION_PREFIX = "▸ "
_VERDICT_RE = re.compile(r"^VERDICT:\s+(NOT READY|INCOMPLETE|READY)\b")

# The most the board may say for each scorecard verdict.
_VERDICT_CEILING = {"READY": "PASS", "INCOMPLETE": "SKIP", "NOT READY": "FAIL"}

# Rows a rung's scorecard ALWAYS prints (v1.1: M7 prints as C8/C10/C11). A card
# missing one did not report that criterion, so it cannot board green.
_REQUIRED_ROWS: dict[str, tuple[str, ...]] = {
    "v1.1": ("ANCHOR", "M1", "M2", "M3", "M4", "M5", "M6", "C8", "C10", "C11", "M8", "M9"),
}

_STATUS_PRIORITY = ["FAIL", "WARN", "SKIP", "PASS"]


@dataclass
class CriterionResult:
    gate: str
    status: str
    detail: str

    @property
    def counted(self) -> bool:
        """Mirrors verify_release_criteria.sh::print_scorecard's tally.

        A per-domain R row (a ``/`` in the gate) is an input to the ANCHOR row,
        and a VOID row is an M-tally entry: neither is aggregated on its own.
        """
        return "/" not in self.gate and self.status != "VOID"


@dataclass
class Scorecard:
    rows: list[CriterionResult]
    verdict: str | None  # READY / INCOMPLETE / NOT READY; None if absent or ambiguous
    verdict_line: str | None
    unparsed: list[str]  # row-like table lines that did not parse
    verdict_lines: list[str] = field(default_factory=list)  # every VERDICT line seen


def _table_bounds(lines: list[str]) -> tuple[int, int] | None:
    rules = [i for i, line in enumerate(lines) if _RULE_RE.match(line.strip())]
    if len(rules) < 2:
        return None
    return rules[0] + 1, rules[1]


def parse_criteria_output(text: str) -> list[CriterionResult]:
    """Parse scripts/verify_release_criteria.sh's fixed-width table rows.

    Row format (verify_release_criteria.sh::print_scorecard): ``gate status
    detail``, columns padded to the widest gate and status. Rows are read from
    between the two rule lines when both are present, otherwise from the whole
    text; lines that don't match (blank lines, section headers, the VERDICT
    line) are skipped here — scan_scorecard reports the ones that should have.
    """
    lines = text.splitlines()
    bounds = _table_bounds(lines)
    if bounds is not None:
        lines = lines[bounds[0] : bounds[1]]
    results = []
    for line in lines:
        match = _ROW_RE.match(line)
        if match:
            gate, status, detail = match.groups()
            results.append(CriterionResult(gate, status, detail.strip()))
    return results


def scan_scorecard(text: str) -> Scorecard:
    """Rows, plus the two things a row list alone hides: the scorecard's own
    VERDICT, and any line inside the table that looks like a row but did not
    parse (an unanticipated label or status must fail loud, not vanish)."""
    lines = text.splitlines()
    unparsed = []
    bounds = _table_bounds(lines)
    if bounds is not None:
        for line in lines[bounds[0] : bounds[1]]:
            if not line.strip() or line.startswith(_SECTION_PREFIX) or _ROW_RE.match(line):
                continue
            unparsed.append(line.strip())
    # Every line that CLAIMS to be the verdict counts, recognised or not (#2327 r2:
    # a malformed sibling must not let a valid line win). Exactly one such line,
    # and it must parse, is a verdict; anything else is none (board_rows caps it
    # at SKIP, naming why).
    verdict_lines = [line.strip() for line in lines if line.startswith("VERDICT:")]
    match = _VERDICT_RE.match(verdict_lines[0]) if len(verdict_lines) == 1 else None
    verdict, verdict_line = (match.group(1), verdict_lines[0]) if match else (None, None)
    return Scorecard(
        parse_criteria_output(text),
        verdict,
        verdict_line,
        unparsed,
        verdict_lines=verdict_lines,
    )


def board_rows(card: Scorecard, required: tuple[str, ...] = ()) -> list[CriterionResult]:
    """The rows the board shows and aggregates: the scorecard's rows, then a
    SKIP row per unparsed line and per missing ``required`` row, then the
    VERDICT ceiling as a counted row."""
    extra = [
        CriterionResult(
            "UNPARSED",
            "SKIP",
            f"row-like table line did not parse (unknown label or status?): {line}",
        )
        for line in card.unparsed
    ]
    if card.rows:
        present = {r.gate for r in card.rows}
        extra += [
            CriterionResult(
                "MISSING",
                "SKIP",
                f"expected row {gate} is absent — the scorecard did not report that "
                "criterion, so the board can be no greener than SKIP",
            )
            for gate in required
            if gate not in present
        ]
    if len(card.verdict_lines) > 1:
        extra.append(
            CriterionResult(
                "VERDICT",
                "SKIP",
                f"ambiguous verdict: {len(card.verdict_lines)} VERDICT lines "
                f"({' | '.join(card.verdict_lines)}) — none of them may win",
            )
        )
    elif card.verdict_lines and card.verdict is None:
        extra.append(
            CriterionResult(
                "VERDICT",
                "SKIP",
                f"unrecognised VERDICT line ({card.verdict_lines[0]}) — not READY, "
                "INCOMPLETE or NOT READY, so the board can be no greener than SKIP",
            )
        )
    elif card.verdict is None:
        extra.append(
            CriterionResult(
                "VERDICT",
                "SKIP",
                "no VERDICT line — the scorecard was truncated or crashed, so the board "
                "can be no greener than SKIP",
            )
        )
    else:
        extra.append(
            CriterionResult("VERDICT", _VERDICT_CEILING[card.verdict], card.verdict_line or "")
        )
    return card.rows + extra


def board_results(card: Scorecard, rung: str) -> list[CriterionResult]:
    """Everything main() syncs for ``card`` — the one path tests drive too.

    With zero parsed rows the sync itself failed (reaching main() at all means
    this rung HAS a scorecard), so a SYNC SKIP row leads; the UNPARSED rows and
    the VERDICT ceiling stay (#2327 r1: all-unparseable rows under
    ``VERDICT: NOT READY`` must still board FAIL). Missing-row checks are
    skipped then — every required row is missing, and SYNC already says why.
    """
    results = board_rows(card, _REQUIRED_ROWS.get(rung, ()))
    if not card.rows:
        # Spec §4 failure mode: never let a broken sync look like a stale
        # PASS/FAIL — report SKIP with a diagnostic instead. (Zero rows is NOT
        # aggregate_gate_status([])'s PENDING, which means "no scorecard yet"
        # and is used only by setup_gh_dashboard.py's initial seed.)
        results = [CriterionResult("SYNC", "SKIP", _EMPTY_PARSE_DETAIL), *results]
    return results


def aggregate_gate_status(results: list[CriterionResult]) -> str:
    """Roll per-criterion statuses into one rung-level status.

    FAIL > WARN > SKIP > PASS over the counted rows; a NOT INSTRUMENTED status
    on a counted row reads as FAIL. Empty input means no scorecard exists yet
    for this rung (spec §6) — that's PENDING, not PASS. Rows but none counted
    is SKIP: nothing verified is never a vacuous PASS.
    """
    if not results:
        return "PENDING"
    statuses = {
        "FAIL" if r.status == "NOT INSTRUMENTED" else r.status for r in results if r.counted
    }
    for candidate in _STATUS_PRIORITY:
        if candidate in statuses:
            return candidate
    return "SKIP"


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
       Counted rows come first (the VERDICT ceiling row ahead of them all),
       then the uncounted ones — per-domain R rows and VOID M-rows — so a
       truncation in step 3 eats those before any row the board aggregates.
    3. Still over cap → hard byte-truncate with an explicit marker.

    The issue COMMENT always carries the full untruncated table, so no
    information is lost overall — only the at-a-glance field is condensed.
    """
    if len(detail_lines.encode()) <= _TEXT_FIELD_MAX_BYTES:
        return detail_lines

    def line(r: CriterionResult) -> str:
        return f"{r.gate}  {r.status}  {r.detail}"

    counted = sorted((r for r in results if r.counted), key=lambda r: r.gate != "VERDICT")
    kept = [line(r) for r in counted if r.status != "PASS"]
    passed = [r.gate for r in counted if r.status == "PASS"]
    if passed:
        kept.append(f"PASS: {', '.join(passed)}")
    uncounted = [r for r in results if not r.counted]
    kept += [line(r) for r in uncounted if r.status != "PASS"]
    uncounted_passed = [r.gate for r in uncounted if r.status == "PASS"]
    if uncounted_passed:
        kept.append(f"PASS (uncounted): {', '.join(uncounted_passed)}")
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

    gh_lib.set_item_single_select(project["id"], item["id"], gate_field["id"], option_id)
    gh_lib.set_item_text(project["id"], item["id"], detail_field["id"], field_detail)
    today = datetime.date.today().isoformat()
    gh_lib.set_item_date(project["id"], item["id"], synced_field["id"], today)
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
    card = scan_scorecard(text)
    results = board_results(card, args.rung)
    for line in card.unparsed:
        print(f"WARNING: row-like table line did not parse: {line}", file=sys.stderr)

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
