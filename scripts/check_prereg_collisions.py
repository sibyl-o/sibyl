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
# A CHILD amendment carries an ORDINAL ("A9 Amendment 1", "§9 Amendment #2").
# The lane registrations are THEMSELVES called amendments in this program
# (A6/A7/A9 amend the kernel), so "amendment" in the H1 cannot distinguish
# base from child — the ordinal does. A child's identity is (lane, ordinal)
# and it never competes for the base (lane, None) slot: the first live
# child ("A9 Amendment 1", #2114, REGISTERED) false-collided with its own
# base registration and blocked every open PR's lint job (2026-09-05).
ORDINAL_PAT = re.compile(r"\bamendment\s+#?(\d{1,3})\b", re.IGNORECASE)
# The STRUCTURAL child signal (panel: H1 prose alone is bypassable in both
# directions — a base doc merely MENTIONING "amendment 2" must not leave
# the base group, and an ordinal-less child must not rejoin it silently).
# A child amendment carries BOTH a machine-readable **Amends:** declaration
# in its head AND an H1 ordinal; Amends without a parseable ordinal is a
# loud named problem, never a silent grouping.
AMENDS_PAT = re.compile(r"^\s*(?:>\s*)?\*\*Amends", re.IGNORECASE)
# A status DECLARATION line: an (optionally blockquoted, optionally
# warning-marked) bolded Status/SUPERSEDED/SIGNATURE opener. Matching is
# scoped to these declarations plus the H1 — NEVER the whole head, because
# narrative prose legitimately mentions other documents' fates ("A8 is
# taken by the voided re-gate campaign") and a doc-wide scan would let
# body text deactivate a live registration (found by the null test).
DECL_PAT = re.compile(
    r"^\s*(?:>\s*)?(?:⚠(?:\uFE0F)?\s*)?\*\*(?:Status|SUPERSEDED|SIGNATURE)", re.IGNORECASE
)
# INACTIVE tokens are only trusted on the H1 or a declaration's OPENING line
# — a signed amendment's continuation legitimately says things like "this
# amendment is not itself a pre-registration of collection" (panel catch).
INACTIVE_PAT = re.compile(
    r"SUPERSEDED|SIGNATURE VOID|VOIDED|not a pre-registration|not itself a\s+pre-?registration",
    re.IGNORECASE,
)
# ACTIVE stays deliberately case-SENSITIVE: verdict tokens are ALL-CAPS by
# convention in this corpus, and a case-insensitive net would match prose
# like "operator-signed" on continuation lines. DRAFT/negation is checked
# BEFORE active and case-insensitively, so "NOT SIGNED" in any casing can
# never classify as active (panel: the negation inversion).
ACTIVE_PAT = re.compile(r"\bSIGNED\b|IN FORCE|\bREGISTERED\b|\bLOCKED\b")
DRAFT_PAT = re.compile(
    r"DRAFT\s*[—–-]\s*proposed|NOT\s+(?:signed|in\s+force|registered)", re.IGNORECASE
)


def _status_windows(lines: list[str], h1: str) -> tuple[str, str, bool]:
    """Return ``(opener_text, window_text, has_declaration)``.

    ``opener_text`` = the H1 plus each declaration's OPENING line — the only
    text INACTIVE tokens are trusted from. ``window_text`` adds up to TWO
    continuation lines per declaration for the active/draft verdict tokens
    (a mid-sentence wrap). Deliberately NOT the whole paragraph: real status
    blocks flow without blank lines straight into narrative (**Numbering:**
    prose mentioning "the voided re-gate campaign"), and a paragraph-greedy
    capture let that narrative deactivate a live registration (null-test
    catch #2)."""
    openers = [h1]
    window = [h1]
    found = False
    limit = min(len(lines), HEAD_LINES)
    for i in range(limit):
        if DECL_PAT.match(lines[i]):
            found = True
            openers.append(lines[i])
            window.append(lines[i])
            for j in (i + 1, i + 2):
                if j < len(lines) and lines[j].strip() and not DECL_PAT.match(lines[j]):
                    window.append(lines[j])
                else:
                    break
    return "\n".join(openers), "\n".join(window), found


def classify(path: Path) -> tuple[tuple[int, int | None], str] | None:
    """Return ``((lane, ordinal), state)`` for registration-class docs, else None.

    ``ordinal`` is None for a base lane registration and the amendment
    number for a child ("A9 Amendment 1" -> (9, 1)). ``state`` is one of
    ``active`` / ``draft`` / ``inactive`` / ``unknown`` / ``ambiguous``.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    lines = text.splitlines()
    h1 = next((ln for ln in lines if ln.startswith("# ")), "")
    if not ROLE_PAT.search(h1):
        return None
    nums = sorted({int(n) for n in NUM_PAT.findall(h1)})
    if not nums:
        return None
    om = ORDINAL_PAT.search(h1)
    h1_ordinal = int(om.group(1)) if om else None
    has_amends = any(AMENDS_PAT.match(ln) for ln in lines[:HEAD_LINES])
    if has_amends and h1_ordinal is None:
        # A doc that declares what it Amends but whose H1 carries no
        # parseable ordinal cannot be keyed — refuse loudly rather than
        # silently collapsing it into the base group (the original false
        # positive) or a guessed child slot.
        return (nums[0], None), "child_no_ordinal"
    ordinal = h1_ordinal if has_amends else None
    if len(nums) > 1:
        # "Amendment to A17: ... A18" — refusing to guess which number is
        # the document's OWN identity beats silently miskeying it into a
        # false collision or past a real one (panel catch).
        return (nums[0], ordinal), "ambiguous"
    openers, window, found = _status_windows(lines, h1)
    if not found and not INACTIVE_PAT.search(h1) and not ACTIVE_PAT.search(h1):
        # No status declaration AT ALL: fail loud. "Unlabeled = draft" hid
        # misses in BOTH directions (two signed docs whose declarations the
        # grammar missed would both read draft — collision invisible).
        state = "unknown"
    elif INACTIVE_PAT.search(openers):
        state = "inactive"
    elif DRAFT_PAT.search(window):
        state = "draft"
    elif ACTIVE_PAT.search(window):
        state = "active"
    else:
        state = "unknown"
    return (nums[0], ordinal), state


def scan(prereg_dir: Path) -> list[str]:
    groups: dict[tuple[int, int | None], dict[str, list[str]]] = {}
    for path in sorted(prereg_dir.glob("*.md")):
        result = classify(path)
        if result is None:
            continue
        key, state = result
        groups.setdefault(key, {}).setdefault(state, []).append(path.name)

    problems: list[str] = []
    for key in sorted(groups, key=lambda k: (k[0], k[1] if k[1] is not None else -1)):
        lane, ordinal = key
        num = f"{lane}" if ordinal is None else f"{lane} Amendment {ordinal}"
        active = groups[key].get("active", [])
        draft = groups[key].get("draft", [])
        for name in groups[key].get("unknown", []):
            problems.append(
                f"A{num}: {name} is a registration-class doc with NO"
                " recognizable status declaration — label it (Status:"
                " DRAFT/SIGNED/SUPERSEDED/...) so the collision check can"
                " classify it"
            )
        for name in groups[key].get("child_no_ordinal", []):
            problems.append(
                f"A{num}: {name} declares **Amends:** but its H1 carries no"
                " parseable 'Amendment <n>' ordinal — title it so the check"
                " can key it as (lane, ordinal)"
            )
        for name in groups[key].get("ambiguous", []):
            problems.append(
                f"A{num}: {name}'s H1 carries MULTIPLE amendment numbers —"
                " make the document's own identity unambiguous"
            )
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
