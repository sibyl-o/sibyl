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

Exit codes. NOTE FOR ANYONE WIRING THIS INTO CI: 0 asserts CONSTRUCTION only —
that every integrity audit which could run, ran and found nothing wrong. It is
never a statement about the instrument's fitness, which remains DISQUALIFIED and
whose registration is VOID. Name any such job "integrity (non-gate)" so a green
check cannot be read as a cleared experiment::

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
from sibyl.research.rsi_experiment.a8_chain import (
    ChainBindingError,
    chain_auditor,
    permutation_record_audit,
)
from sibyl.research.rsi_experiment.a8_gate import GateResult, structural_audits

EXIT_SOUND, EXIT_DEFECT, EXIT_NO_CORPUS = 0, 1, 2
EXIT_UNVERIFIABLE, EXIT_TOOL_FAILED, EXIT_WRONG_CORPUS = 3, 4, 5

#: Printed on EVERY terminal path, including the one the sealed corpus actually
#: takes. A disclaimer that appears only on the paths nobody hits is decoration.
_DISQUALIFIED_NOTE = (
    "This is not a gate result. The instrument remains DISQUALIFIED on\n"
    "identification (44.84x the bias budget) and the registration VOID."
)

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


def _classify(finding: Any) -> str:
    """SOUND / DEFECT / UNVERIFIABLE, from a STRUCTURAL marker, never prose.

    An audit that reports not-ok because it could not LOOK is a different
    finding from one that looked and found a defect, and collapsing them would
    repeat the mistake the recompute script's exit codes were split to avoid.

    An earlier version classified by substring, treating any detail containing
    "refused" as unverifiable. That was backwards for the case that matters
    most: the real fed_history auditor RAISES on a genuine hash mismatch — a
    spliced or edited history — and `structural_audits` renders that as "chain
    audit refused: …". So an actual integrity DEFECT would have been reported
    UNVERIFIABLE and exited 3, inverting the one distinction this runner exists
    to make. The marker is now set by the code that knows which case it is.

    The unverifiable test comes FIRST, before `ok`: an auditor that returns
    ok=True while declaring it could not verify must not be laundered into
    SOUND.
    """
    if finding.measured.get("unverifiable"):
        return "UNVERIFIABLE"
    return "SOUND" if finding.ok else "DEFECT"


def _chain_auditor(corpus: Path) -> Any | None:
    """The real fed_history verifier, bound — or None if it cannot be.

    ``a7_collector.audit_a7_fed_history`` recomputes every rendering from the
    seed and compares it to the recorded hashes. ``a8_chain`` rebuilds the
    ``A7CollectionConfig`` it needs from the REGISTERED A7 table plus the run's
    provenance, so the geometry comes from the signed constants rather than from
    the data under test.

    A binding FAILURE returns None, which the caller renders UNVERIFIABLE: "we
    could not look" must never be reported as "we looked and it is clean".
    """
    try:
        return chain_auditor(corpus)
    except ChainBindingError as exc:
        print(f"chain  auditor could not be bound: {exc}", file=sys.stderr)
        return None


def _f_stream_rate(rows: list[dict]) -> float | None:
    """The f-stream ineligible rate — REPORTED, never compared. This is G2.

    G2 exists to detect the generator running off-spec, by comparing this rate
    against a registered baseline. That comparison is deliberately NOT rendered
    here, and would be worthless if it were: ``f_baseline_rate = 0.0216`` is
    ``83/3840`` — the f-stream row count of THIS corpus. Comparing the corpus
    against a baseline computed from it tests whether it equals itself, and
    duly passes at a difference of 0.000015 inside a +/-0.02 band. That is
    blocker B2, and a check with no discriminatory power is worse than no check
    because it prints a green light.

    So the rate is surfaced as a measurement. G2 becomes a real check only
    against a corpus the baseline did not come from, which is a question for
    the next registration, not for this runner.
    """
    f = [r for r in rows if r.get("stream") == "f"]
    if not f:
        return None
    return sum(1 for r in f if r.get("status", "").startswith("ineligible")) / len(f)


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else Path(SEALED_CORPUS_PATH)
    if not path.is_file():
        print(f"corpus not found: {path}", file=sys.stderr)
        return EXIT_NO_CORPUS

    # Read ONCE. Hashing one read and auditing a second would let the tool print
    # "seal verified" about bytes it never audited — a race an integrity runner
    # least of all may carry.
    try:
        raw = path.read_bytes()
    except OSError as exc:
        print(f"tool failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_TOOL_FAILED
    digest = hashlib.sha256(raw).hexdigest()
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
        rows = [json.loads(x) for x in raw.decode().splitlines() if x.strip()]
        worlds = sorted({str(r["world_block_id"]) for r in rows})
        print(f"rows    {len(rows)}   worlds {len(worlds)}")
        print(f"status  {dict(Counter(r['status'] for r in rows))}")
        print()
        findings = list(structural_audits(rows, A8_CONSTANTS, chain_audit=_chain_auditor(path)))
        # A binding failure here is "we could not look", not a defect and not a
        # crash. Letting ChainBindingError escape would take the whole run to
        # EXIT_TOOL_FAILED and report nothing about the audits that DID run.
        try:
            findings.append(permutation_record_audit(rows, path))
        except ChainBindingError as exc:
            findings.append(
                GateResult(
                    "permutation_record",
                    False,
                    f"NOT VERIFIED — {exc}",
                    {"unverifiable": 1.0},
                )
            )
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        print(f"tool failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_TOOL_FAILED

    print("=== CORPUS INTEGRITY (construction, NOT a gate verdict) ===")
    verdicts = []
    for f in findings:
        v = _classify(f)
        verdicts.append(v)
        print(f"  {v:12s} {f.name:26s} {f.detail[:78]}")

    # The world count is REPORTED, never compared to a floor. `b_worlds` is
    # unregistrable for A8 (blocker B4) and inventing one from the observed
    # count would be blocker B2 — a baseline derived from the corpus it is
    # tested against. A measurement with no verdict attached is the honest form.
    print()
    print(f"  MEASURED     world_count                {len(worlds)} (no registrable floor; B4)")
    rate = _f_stream_rate(rows)
    if rate is not None:
        print(
            f"  MEASURED     f_ineligible_rate          {rate:.6f} = "
            f"{round(rate * 3840)}/3840 — IDENTICAL to the VOID baseline 0.0216 "
            f"BY CONSTRUCTION, not by agreement; no comparison is registrable (B2)"
        )

    print()
    if "DEFECT" in verdicts:
        n = verdicts.count("DEFECT")
        print(f"{n} structural DEFECT(s). This says the corpus is not built as claimed.")
        print(_DISQUALIFIED_NOTE)
        return EXIT_DEFECT
    if "UNVERIFIABLE" in verdicts:
        n = verdicts.count("UNVERIFIABLE")
        print(f"{n} audit(s) UNVERIFIABLE — no defect proven, and none ruled out.")
        # This is the path the sealed corpus actually takes, so it is the path
        # most likely to be quoted. It gets the disclaimer for that reason.
        print(_DISQUALIFIED_NOTE)
        return EXIT_UNVERIFIABLE
    print("Every audit SOUND: the corpus is built as claimed.")
    print(_DISQUALIFIED_NOTE)
    return EXIT_SOUND


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
