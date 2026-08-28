#!/usr/bin/env python3
"""Lint that flags TODOs.md items still marked open but referenced PRs are MERGED.

Pattern observation #16 (audit 2026-05-21 → 2026-05-22): each "keep going"
cycle finds ≥30% of "open" items in TODOS.md are actually shipped. The
bookkeeping drift recurs because TODO bullets cite PR numbers like
"shipped via PR #310" or "fixed by PR #313 + #314"; when those PRs
merge, the bullets stay ``[ ]`` open. This lint catches the class.

Algorithm:

  1. Read TODOS.md, find ``- [ ]`` bullets (open items).
  2. Extract PR numbers from each bullet (``#NNN`` or ``PR #NNN`` patterns).
  3. For each PR, call ``gh pr view NNN --json state`` and check if MERGED.
  4. Report bullets whose ALL referenced PRs are merged — high-confidence
     stale candidates.

The lint is intentionally conservative — bullets that mention a PR are not
necessarily resolved by that PR (could cite it as related work, prior
context, etc.). It outputs CANDIDATE-STALE for operator review, not
automatic auto-close.

Usage:

    # Local check, exits 0 (advisory only)
    uv run python scripts/check_todos_against_repo.py

    # CI check, exits 1 when candidates found (forces operator to verify)
    uv run python scripts/check_todos_against_repo.py --strict

    # JSON output for tooling
    uv run python scripts/check_todos_against_repo.py --json

Without ``gh`` on PATH or auth, the script exits 0 with a skip message
(advisory tool; shouldn't break offline workflows).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

TODOS_PATH = Path(__file__).resolve().parents[1] / "TODOS.md"

# Match "- [ ] ..." with content. Capture group 1 = bullet body.
_OPEN_BULLET = re.compile(r"^- \[ \] (.+?)$", re.MULTILINE)

# Extract bare PR refs from bullet body.  Examples that should match:
#   "shipped via PR #310"
#   "PR #313 + PR #314"
#   "(via #229 + #232)"
# Excludes "ADR-002" and other non-PR-numeric refs.
_PR_REF = re.compile(r"#(\d{2,5})\b")


@dataclass
class Bullet:
    """One ``- [ ]`` bullet from TODOS.md."""

    line_no: int  # 1-based
    body: str
    pr_refs: list[int]


@dataclass
class Finding:
    """One candidate-stale finding for operator review."""

    bullet: Bullet
    merged_prs: list[int]
    open_prs: list[int]
    unknown_prs: list[int]

    @property
    def all_merged(self) -> bool:
        """True when every referenced PR is MERGED — strong stale signal."""
        return (
            bool(self.merged_prs)
            and not self.open_prs
            and not self.unknown_prs
        )


def _extract_open_bullets(text: str) -> list[Bullet]:
    """Walk TODOS.md, return one Bullet per open ``[ ]`` entry."""
    out: list[Bullet] = []
    for match in _OPEN_BULLET.finditer(text):
        body = match.group(1)
        line_no = text[: match.start()].count("\n") + 1
        prs = sorted({int(m.group(1)) for m in _PR_REF.finditer(body)})
        if not prs:
            # No PR ref — can't lint mechanically. Skip.
            continue
        out.append(Bullet(line_no=line_no, body=body, pr_refs=prs))
    return out


def _gh_pr_state(pr_number: int) -> str | None:
    """Return 'MERGED' / 'OPEN' / 'CLOSED' / None (unknown).

    Uses ``gh pr view <N> --json state``. None on any failure (auth,
    network, malformed) so the lint stays advisory.
    """
    try:
        result = subprocess.run(
            ["gh", "pr", "view", str(pr_number), "--json", "state"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            return None
        return json.loads(result.stdout).get("state")
    except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
        return None


def check(todos_path: Path = TODOS_PATH) -> list[Finding]:
    """Run the lint, return findings."""
    if not todos_path.exists():
        return []
    text = todos_path.read_text()
    bullets = _extract_open_bullets(text)
    findings: list[Finding] = []
    for bullet in bullets:
        merged: list[int] = []
        open_: list[int] = []
        unknown: list[int] = []
        for pr in bullet.pr_refs:
            state = _gh_pr_state(pr)
            if state == "MERGED":
                merged.append(pr)
            elif state in {"OPEN", "CLOSED"}:
                open_.append(pr)
            else:
                unknown.append(pr)
        # Only emit a finding when at least one PR is merged.
        if merged:
            findings.append(
                Finding(
                    bullet=bullet,
                    merged_prs=merged,
                    open_prs=open_,
                    unknown_prs=unknown,
                )
            )
    return findings


def _format_human(findings: list[Finding]) -> str:
    """Pretty output. Strong candidates (all PRs merged) listed first."""
    if not findings:
        return "✓ No candidate-stale TODOs found."
    strong = [f for f in findings if f.all_merged]
    weak = [f for f in findings if not f.all_merged]
    lines = [
        f"Found {len(findings)} candidate-stale TODO(s) "
        f"({len(strong)} strong, {len(weak)} weak).",
        "",
    ]
    if strong:
        lines.append("=== STRONG (all referenced PRs MERGED) ===")
        for f in strong:
            lines.append(
                f"  TODOS.md:{f.bullet.line_no}  PRs merged: "
                f"{', '.join(f'#{n}' for n in f.merged_prs)}"
            )
            preview = f.bullet.body[:120]
            lines.append(f"    body: {preview}{'...' if len(f.bullet.body) > 120 else ''}")
        lines.append("")
    if weak:
        lines.append("=== WEAK (some PRs merged, others open/unknown) ===")
        for f in weak:
            lines.append(
                f"  TODOS.md:{f.bullet.line_no}  merged: "
                f"{', '.join(f'#{n}' for n in f.merged_prs)}  "
                f"other: {', '.join(f'#{n}' for n in (f.open_prs + f.unknown_prs))}"
            )
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 when strong candidates found (CI gate).",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit findings as JSON.",
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=TODOS_PATH,
        help="Path to TODOS.md (default: repo-root TODOS.md).",
    )
    args = parser.parse_args(argv)

    # Skip cleanly when gh isn't available (offline workflows shouldn't break).
    if subprocess.run(
        ["gh", "--version"],
        capture_output=True,
        check=False,
    ).returncode != 0:
        print("check_todos_against_repo: gh CLI not on PATH — skipping (advisory).")
        return 0

    findings = check(args.path)

    if args.json_output:
        out = [
            {
                "line": f.bullet.line_no,
                "body": f.bullet.body,
                "merged_prs": f.merged_prs,
                "open_prs": f.open_prs,
                "unknown_prs": f.unknown_prs,
                "all_merged": f.all_merged,
            }
            for f in findings
        ]
        print(json.dumps(out, indent=2))
    else:
        print(_format_human(findings))

    if args.strict and any(f.all_merged for f in findings):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
