#!/usr/bin/env python3
"""Registration-collision check for docs/preregistration/ (TODOS PREREG-FU-1).

The incident this guards (2026-09-02/05): two parallel sessions each drafted,
panel-reviewed, and obtained operator signatures on an "A9" amendment within
4 minutes 31 seconds of each other — two SIGNED registrations of the same
amendment number carrying CONTRADICTORY estimands (q90 vs p95) sat in the
repo for three days until a docs sync tripped over the second file. A memory
note is not a control; this scan is.

Rules, per amendment number (the ``A<n>`` lane tokens):

1. At most ONE active (signed / in-force / registered / locked) document may
   carry a given amendment number.
2. A draft-status document may not share a number with an active one — a
   lingering same-number draft is the collision precursor.

Scope: only REGISTRATION-CLASS documents participate — the H1 must read as an
amendment / pre-registration / calibration study. Companion documents that
share a lane number but explicitly disclaim registration status (e.g. the A8
path-forward PLAN, the A8 blockers list — both say "not a pre-registration")
are excluded by role and by disclaimer. Documents whose head carries
SUPERSEDED or a voided signature are inactive history and never collide.

Exit 0 = clean; exit 1 = collision (each offending group printed); this is a
repo-state check, not a detector — there is no exit 42 here.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

HEAD_LINES = 60

ROLE_PAT = re.compile(r"amendment|pre-?registration|calibration study", re.IGNORECASE)
NUM_PAT = re.compile(r"\bA(\d+)\b")
# A status DECLARATION line: an (optionally blockquoted, optionally
# warning-marked) bolded Status/SUPERSEDED/SIGNATURE opener. Matching is
# scoped to these declarations plus the H1 — NEVER the whole head, because
# narrative prose legitimately mentions other documents' fates ("A8 is
# taken by the voided re-gate campaign") and a doc-wide scan would let
# body text deactivate a live registration (found by the null test).
DECL_PAT = re.compile(r"^\s*(?:>\s*)?(?:⚠️?\s*)?\*\*(?:Status|SUPERSEDED|SIGNATURE)", re.IGNORECASE)
INACTIVE_PAT = re.compile(
    r"SUPERSEDED|SIGNATURE VOID|VOIDED|not a pre-registration|not itself a\s+pre-?registration",
    re.IGNORECASE,
)
ACTIVE_PAT = re.compile(r"\bSIGNED\b|IN FORCE|\bREGISTERED\b|\bLOCKED\b")
DRAFT_PAT = re.compile(r"DRAFT — proposed|NOT signed|NOT in force")


def _status_text(lines: list[str], h1: str) -> str:
    """The H1 plus each declaration's opening line and ONE continuation line.

    Deliberately NOT the whole paragraph: real status blocks flow without
    blank lines straight into narrative (**Numbering:** prose mentioning
    "the voided re-gate campaign"), and a paragraph-greedy capture let that
    narrative deactivate a live registration (second null-test catch). Every
    real declaration puts its verdict token on its opening line; one
    continuation line covers a mid-sentence wrap of the token itself."""
    parts = [h1]
    limit = min(len(lines), HEAD_LINES)
    for i in range(limit):
        if DECL_PAT.match(lines[i]):
            parts.append(lines[i])
            if i + 1 < len(lines) and lines[i + 1].strip():
                parts.append(lines[i + 1])
    return "\n".join(parts)


def classify(path: Path) -> tuple[int, str] | None:
    """Return ``(amendment_number, state)`` for registration-class docs, else None.

    ``state`` is one of ``active`` / ``draft`` / ``inactive``.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    lines = text.splitlines()
    h1 = next((ln for ln in lines if ln.startswith("# ")), "")
    if not ROLE_PAT.search(h1):
        return None
    m = NUM_PAT.search(h1)
    if not m:
        return None
    status = _status_text(lines, h1)
    if INACTIVE_PAT.search(status):
        state = "inactive"
    elif ACTIVE_PAT.search(status):
        state = "active"
    elif DRAFT_PAT.search(status):
        state = "draft"
    else:
        # No recognizable status declaration: treat as draft — the safe
        # direction, because an unlabeled doc sharing a signed number is
        # exactly the ambiguity this check exists to refuse.
        state = "draft"
    return int(m.group(1)), state


def scan(prereg_dir: Path) -> list[str]:
    groups: dict[int, dict[str, list[str]]] = {}
    for path in sorted(prereg_dir.glob("*.md")):
        result = classify(path)
        if result is None:
            continue
        num, state = result
        groups.setdefault(num, {}).setdefault(state, []).append(path.name)

    problems: list[str] = []
    for num in sorted(groups):
        active = groups[num].get("active", [])
        draft = groups[num].get("draft", [])
        if len(active) > 1:
            problems.append(f"A{num}: {len(active)} ACTIVE registrations — {', '.join(active)}")
        if active and draft:
            problems.append(
                f"A{num}: active registration {active[0]} coexists with "
                f"non-superseded draft(s) {', '.join(draft)}"
            )
    return problems


def main(argv: list[str]) -> int:
    prereg_dir = Path(argv[1]) if len(argv) > 1 else Path("docs/preregistration")
    if not prereg_dir.is_dir():
        print(f"check_prereg_collisions: no such dir {prereg_dir}", file=sys.stderr)
        return 1
    problems = scan(prereg_dir)
    if problems:
        print("PREREGISTRATION COLLISION(S):", file=sys.stderr)
        for p in problems:
            print(f"  ✗ {p}", file=sys.stderr)
        print(
            "  Rule: one active registration per amendment number; supersede or"
            " renumber before signing (pull immediately before signing — the"
            " 2026-09-02 A9 collision was a 4.5-minute merge race).",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
