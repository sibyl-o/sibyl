#!/usr/bin/env python
"""Recompute the A8 sharp identified bias bound from a sealed A7 corpus.

``a8_constants.SHARP_BOUND_MEASURED`` is a RECORDED number, and on 2026-08-30 it
was found to disagree with the pre-registration that quotes it (#2024): the
constant said 0.176673 / 35.8x, the corrected pre-registration said 0.22112 /
44.8x. The constant had been computed by a version that silently dropped worlds
whose contrast stream was wholly unscored; ``sharp_bias_interval_per_world`` was
fixed to retain those at full width, and the constant was never recomputed.

A measurement that cannot be re-derived from the code that supposedly produced
it should not gate a launch decision. This script is that re-derivation.

    uv run python scripts/rsi_a8_recompute.py [CORPUS.jsonl]

Provenance is checked HERE, not left to the operator. When a sibling
``outcome.json`` records a ``seal=<sha256>``, the corpus is hashed and must
match it; an unverifiable corpus is refused rather than measured, because a
number recomputed from an unknown file would carry exactly the false authority
this script exists to strip from the constant.

Exit codes are the contract. "Measured and stale", "never measured", and "the
tool itself broke" are three different events, and collapsing them would repeat
the mistake this script exists to catch::

    0  the constant agrees with the recompute
    1  STALE: measured, and it disagrees with the constant
    2  corpus not found
    3  no measurement: the gate failed CLOSED on a structural corpus defect,
       or the bound came back non-finite
    4  the tool itself failed (unreadable/malformed corpus, internal error)
    5  seal mismatch: the corpus is not the one the run sealed
    6  a DIFFERENT corpus than the constants describe: measured and reported,
       but no staleness verdict is claimed, because comparing a recompute of
       one corpus against a constant measured on another answers no question
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from collections import Counter
from pathlib import Path

from sibyl.research.rsi_experiment.a8_bias_gate import check_g1_bias
from sibyl.research.rsi_experiment.a8_constants import (
    A8_CONSTANTS,
    BIAS_BUDGET,
    SEALED_CORPUS_SHA256,
    SHARP_BOUND_MEASURED,
)

DEFAULT_CORPUS = Path("data/research/rsi_run4_a7/corpus_sealed.jsonl")

#: the constant and the recompute are the same measurement or they are not; a
#: tolerance this tight only absorbs float formatting, never a real drift
AGREEMENT_TOL = 1e-5

EXIT_OK, EXIT_STALE, EXIT_NO_CORPUS = 0, 1, 2
EXIT_NO_MEASUREMENT, EXIT_TOOL_FAILED, EXIT_SEAL_MISMATCH = 3, 4, 5
EXIT_WRONG_CORPUS = 6


def verify_seal(path: Path) -> tuple[bool | None, str]:
    """``(ok, detail)``. ``ok is None`` when no seal is recorded to check against.

    Deliberately three-valued: "no seal recorded" is not "seal verified", and a
    tool that returned a bare bool would let the first silently pass as the
    second.
    """
    outcome = path.parent / "outcome.json"
    if not outcome.is_file():
        return None, f"no outcome.json beside {path.name} — seal unverifiable"
    try:
        recorded = json.loads(outcome.read_text()).get("detail", "")
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"outcome.json unreadable ({exc}) — seal unverifiable"
    if "seal=" not in recorded:
        return None, "outcome.json records no seal= — unverifiable"
    want = recorded.split("seal=", 1)[1].strip().split()[0]
    got = hashlib.sha256(path.read_bytes()).hexdigest()
    if got == want:
        return True, f"seal verified {got[:12]}…"
    return False, f"SEAL MISMATCH: file {got[:12]}… != recorded {want[:12]}…"


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else DEFAULT_CORPUS
    if not path.is_file():
        print(f"corpus not found: {path}", file=sys.stderr)
        return EXIT_NO_CORPUS

    sealed, detail = verify_seal(path)
    print(f"corpus  {path}")
    print(f"seal    {detail}")
    if sealed is False:
        print("refusing to measure an unsealed corpus.", file=sys.stderr)
        return EXIT_SEAL_MISMATCH

    # TWO DIFFERENT guarantees, and the seal check above only gives the first:
    #   outcome.json     — "this file is what that run sealed"
    #   SEALED_CORPUS_SHA256 — "this is the corpus THE CONSTANTS were measured on"
    # Without the second, `SEALED_CORPUS_SHA256` would be a registered value that
    # nothing reads — exactly the defect filed as #2031 about
    # `bootstrap_seed`/`bootstrap_draws`, reintroduced by the commit that records
    # it. Comparing a recompute of some OTHER corpus against SHARP_BOUND_MEASURED
    # answers no question, so say so rather than printing a staleness verdict.
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    same_corpus = digest == SEALED_CORPUS_SHA256
    if not same_corpus:
        print(
            f"corpus  {digest[:12]}… is NOT the corpus the constants describe "
            f"({SEALED_CORPUS_SHA256[:12]}…) — measuring, but the staleness "
            f"comparison below is not meaningful."
        )

    try:
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        worlds = {r["world_block_id"] for r in rows}
        print(f"rows    {len(rows)}   worlds {len(worlds)}")
        print(f"status  {dict(Counter(r['status'] for r in rows))}")
        print()
        # Pass the REGISTERED bootstrap parameters explicitly. `check_g1_bias`
        # reads only bar_m/bias_budget/bias_bound_z from the mapping and
        # otherwise falls back to its own keyword defaults, so
        # `bootstrap_seed`/`bootstrap_draws` are pre-registered values that no
        # consumer reads (verified by mutation: editing them in the registration
        # does not move the number). They equal the defaults today, so this
        # changes no result — it makes the registration BINDING here, so a
        # future edit to either cannot silently diverge from the other.
        measured = check_g1_bias(
            rows,
            A8_CONSTANTS,
            n_boot=int(A8_CONSTANTS["bootstrap_draws"]),
            seed=int(A8_CONSTANTS["bootstrap_seed"]),
        ).measured
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        # the TOOL failed; that is not a finding about the constant
        print(f"tool failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_TOOL_FAILED

    if "worst_bound" not in measured:
        # the gate fails closed BEFORE measuring when a world is missing a
        # contrast stream entirely — a structural defect, not a measurement
        print("gate FAILED CLOSED before measuring; there is NO measurement.")
        for key in ("worlds_included", "worlds_all_unscored", "worlds_absent"):
            if key in measured:
                print(f"  {key:22s} {int(measured[key])}")
        return EXIT_NO_MEASUREMENT

    bound = float(measured["worst_bound"])
    if not math.isfinite(bound) or not math.isfinite(SHARP_BOUND_MEASURED):
        # `abs(nan - x) > TOL` is FALSE, so an unguarded comparison would print
        # "the constant agrees" and exit 0 on a bound that was never computed —
        # the same NaN fail-open this project fixed in the DSR gate
        print(f"NON-FINITE bound {bound!r}; there is NO measurement to compare.")
        return EXIT_NO_MEASUREMENT

    print("=== recomputed ===")
    print(f"  worst_bound          {bound:.6f}")
    print(f"  ratio                {measured['worst_over_budget']:.2f}x")
    print(f"  interval             [{measured['sharp_lo']:+.6f}, {measured['sharp_hi']:+.6f}]")
    print(f"  worlds included      {int(measured['worlds_included'])}")
    print(f"  worlds all_unscored  {int(measured['worlds_all_unscored'])}")
    print(f"  worlds absent        {int(measured['worlds_absent'])}")
    print()
    print("=== vs the recorded constant ===")
    recorded_ratio = SHARP_BOUND_MEASURED / BIAS_BUDGET
    print(f"  SHARP_BOUND_MEASURED {SHARP_BOUND_MEASURED:.6f} ({recorded_ratio:.1f}x)")
    print(f"  recomputed           {bound:.6f} ({measured['worst_over_budget']:.1f}x)")

    if not same_corpus:
        print("\n  DIFFERENT CORPUS: no staleness verdict is claimed.")
        return EXIT_WRONG_CORPUS

    drift = abs(bound - SHARP_BOUND_MEASURED)
    if drift > AGREEMENT_TOL:
        print(f"\n  STALE: the constant differs from the recompute by {drift:.6f}")
        return EXIT_STALE
    print("\n  the constant agrees with the recompute")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
