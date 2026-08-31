#!/usr/bin/env python
"""A8 corpus INTEGRITY runner — how the corpus was BUILT, not how it scored.

This is deliberately NOT an A8 gate driver, and the distinction is the whole
point. A confirmatory gate driver written now would repeat the failure mode
issue #2041 documents: code preceding spec, constants acquiring provenance from
whatever data happens to be nearby. The A8 pre-registration is VOID (two signed
parameter sets failed power), the sealed corpus is DISQUALIFIED on
identification (sharp bound 0.221116 vs a 0.004931 budget, 44.84x, and the width
is a logical bound no sample size reduces), and the corpus is BURNED for
confirmatory use. Nothing here may emit a gate verdict — blocker **B5** in
``docs/preregistration/2026-08-31-a8-registration-blockers.md``.

What it DOES answer is a different and still-answerable question: was this
corpus constructed the way it claims? Every world in exactly one round; all
three streams present; a complete permutation per world; one model and one
instrument sha throughout; the fed_history chain recomputing to the recorded
hashes. Those are facts about construction, they are exact and free, and they
hold or fail regardless of what any registration says.

    uv run python scripts/rsi_a8_integrity.py [CORPUS.jsonl]

Vocabulary is deliberately not the gate's. Findings are SOUND / DEFECT /
UNVERIFIABLE, never PASS / FAIL, so that no output of this script can be quoted
as a gate result — see B5, whose defect is "parallel green metrics", not a wrong
number.

Exit codes::

    0  every audit SOUND
    1  a structural DEFECT was found
    2  corpus not found
    3  something is UNVERIFIABLE (no defect proven, none ruled out either)
    4  the tool itself failed
    5  seal mismatch, or not the corpus the constants describe
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from sibyl.research.rsi_experiment.a8_constants import (
    A8_CONSTANTS,
    SEALED_CORPUS_PATH,
    SEALED_CORPUS_SHA256,
)
from sibyl.research.rsi_experiment.a8_gate import structural_audits

EXIT_SOUND, EXIT_DEFECT, EXIT_NO_CORPUS = 0, 1, 2
EXIT_UNVERIFIABLE, EXIT_TOOL_FAILED, EXIT_WRONG_CORPUS = 3, 4, 5

#: WHY IT IS LEGITIMATE TO READ A VOID REGISTRATION AT ALL.
#: Reading ``A8_CONSTANTS`` here looks like it should trip B5, and would if this
#: script consumed the registration's DECISION parameters. It does not.
#: ``structural_audits`` reads exactly two keys — ``streams`` and
#: ``block_slots`` — which describe how the corpus was CONSTRUCTED, not what
#: verdict to reach about it. It touches no ``bias_budget``, no ``alpha_pass``,
#: no ``bar_m``: none of the values whose authority the void registration
#: forfeited. The design facts remain true regardless of whether the gate
#: parameters were ever defensible, which is exactly why the integrity question
#: is still answerable while the confirmatory one is not.
#: If a future edit makes this script read a decision parameter, that is a B5
#: violation and this comment is the record that it was deliberate before.
_DESIGN_KEYS_ONLY = ("streams", "block_slots")

#: An audit that reports not-ok because it could not LOOK is a different finding
#: from one that looked and found a defect. Collapsing them would repeat the
#: mistake the recompute script's exit codes were split to avoid.
_UNVERIFIABLE_MARKERS = ("NOT VERIFIED", "refused")


def _classify(detail: str, ok: bool) -> str:
    if ok:
        return "SOUND"
    return "UNVERIFIABLE" if any(m in detail for m in _UNVERIFIABLE_MARKERS) else "DEFECT"


def _chain_auditor() -> Any | None:
    """The real fed_history verifier, if it can be bound.

    ``a7_collector.audit_a7_fed_history`` recomputes every rendering, and takes
    a collection config this script does not have. Returning None means the
    chain reports UNVERIFIABLE, which is the honest answer — not a pass.
    """
    return None


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else Path(SEALED_CORPUS_PATH)
    if not path.is_file():
        print(f"corpus not found: {path}", file=sys.stderr)
        return EXIT_NO_CORPUS

    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    print(f"corpus  {path}")
    if digest != SEALED_CORPUS_SHA256:
        print(
            f"corpus  {digest[:12]}… is NOT the corpus the constants describe "
            f"({SEALED_CORPUS_SHA256[:12]}…).",
            file=sys.stderr,
        )
        return EXIT_WRONG_CORPUS
    print(f"seal    verified {digest[:12]}…")

    try:
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        worlds = sorted({str(r["world_block_id"]) for r in rows})
        print(f"rows    {len(rows)}   worlds {len(worlds)}")
        print(f"status  {dict(Counter(r['status'] for r in rows))}")
        print()
        findings = structural_audits(rows, A8_CONSTANTS, chain_audit=_chain_auditor())
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        print(f"tool failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_TOOL_FAILED

    print("=== CORPUS INTEGRITY (construction, NOT a gate verdict) ===")
    verdicts = []
    for f in findings:
        v = _classify(f.detail, f.ok)
        verdicts.append(v)
        print(f"  {v:12s} {f.name:26s} {f.detail[:78]}")

    # The world count is REPORTED, never compared to a floor. `b_worlds` is
    # unregistrable for A8 (blocker B4) and inventing one from the observed
    # count would be blocker B2 — a baseline derived from the corpus it is
    # tested against. A measurement with no verdict attached is the honest form.
    print()
    print(f"  MEASURED     world_count                {len(worlds)} (no registrable floor; B4)")

    print()
    if "DEFECT" in verdicts:
        n = verdicts.count("DEFECT")
        print(f"{n} structural DEFECT(s). This says the corpus is not built as claimed.")
        print("It says NOTHING about the instrument's verdict, which remains DISQUALIFIED.")
        return EXIT_DEFECT
    if "UNVERIFIABLE" in verdicts:
        n = verdicts.count("UNVERIFIABLE")
        print(f"{n} audit(s) UNVERIFIABLE — no defect proven, and none ruled out.")
        return EXIT_UNVERIFIABLE
    print("Every audit SOUND: the corpus is built as claimed.")
    print("This is not a gate result. The instrument remains DISQUALIFIED on")
    print("identification (44.84x the bias budget) and the registration VOID.")
    return EXIT_SOUND


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
