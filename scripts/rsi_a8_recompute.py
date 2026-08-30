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

Default corpus is the sealed run-4 A7 ledger. Verify its seal first::

    sha256sum data/research/rsi_run4_a7/corpus_sealed.jsonl
    # must equal the `seal=` recorded in the sibling outcome.json

Exit 0 = constant agrees with the recompute, 1 = STALE (or the gate failed
closed on a structural corpus defect), 2 = corpus not found.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

from sibyl.research.rsi_experiment.a8_bias_gate import check_g1_bias
from sibyl.research.rsi_experiment.a8_constants import (
    A8_CONSTANTS,
    BIAS_BUDGET,
    SHARP_BOUND_MEASURED,
)

DEFAULT_CORPUS = Path("data/research/rsi_run4_a7/corpus_sealed.jsonl")

#: the constant and the recompute are the same measurement or they are not; a
#: tolerance this tight only absorbs float formatting, never a real drift
AGREEMENT_TOL = 1e-5


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else DEFAULT_CORPUS
    if not path.is_file():
        print(f"corpus not found: {path}", file=sys.stderr)
        return 2

    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    worlds = {r["world_block_id"] for r in rows}
    print(f"corpus  {path}")
    print(f"rows    {len(rows)}   worlds {len(worlds)}")
    print(f"status  {dict(Counter(r['status'] for r in rows))}")
    print()

    measured = check_g1_bias(rows, A8_CONSTANTS).measured
    if "worst_bound" not in measured:
        # the gate fails closed BEFORE measuring when a world is missing a
        # contrast stream entirely — a structural defect, not a measurement
        print("gate FAILED CLOSED before measuring; nothing to compare.")
        for key in ("worlds_included", "worlds_all_unscored", "worlds_absent"):
            if key in measured:
                print(f"  {key:22s} {int(measured[key])}")
        return 1

    print("=== recomputed ===")
    print(f"  worst_bound          {measured['worst_bound']:.6f}")
    print(f"  ratio                {measured['worst_over_budget']:.2f}x")
    print(f"  interval             [{measured['sharp_lo']:+.6f}, {measured['sharp_hi']:+.6f}]")
    print(f"  worlds included      {int(measured['worlds_included'])}")
    print(f"  worlds all_unscored  {int(measured['worlds_all_unscored'])}")
    print(f"  worlds absent        {int(measured['worlds_absent'])}")
    print()
    print("=== vs the recorded constant ===")
    recorded_ratio = SHARP_BOUND_MEASURED / BIAS_BUDGET
    print(f"  SHARP_BOUND_MEASURED {SHARP_BOUND_MEASURED:.6f} ({recorded_ratio:.1f}x)")
    print(
        f"  recomputed           {measured['worst_bound']:.6f} "
        f"({measured['worst_over_budget']:.1f}x)"
    )

    drift = abs(measured["worst_bound"] - SHARP_BOUND_MEASURED)
    if drift > AGREEMENT_TOL:
        print(f"\n  STALE: the constant differs from the recompute by {drift:.6f}")
        return 1
    print("\n  the constant agrees with the recompute")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
