#!/usr/bin/env python
"""A6 frozen derivation driver — the single deterministic function
corpus → {sufficiency verdicts, crit1/2/3, viability, §2.6 certificate}
(amendment docs/preregistration/DRAFT-2026-08-20-criteria-lane-amendment-a6.md,
signed off 2026-08-20; §3 step 2).

FREEZE CONTRACT: this file's sha256 (with the library modules it drives —
a6_constants / corpus / llm_nulls / corpus_sufficiency / derivation) is
recorded in the amendment's §4 freeze record BEFORE any calibration call.
Thresholds are a pure function of (sealed corpus, this code, base seed).
Any post-freeze change is a §2.7 protocol deviation applicable only to a
run-5 lineage.

SCRIPT_CONSTANTS below is a VERBATIM copy of the §2.8 table; startup
asserts equality with the library's canonical A6_CONSTANTS — a mismatch
aborts before any computation (§2.7 deviation, fail-closed).

Usage:
    rsi_derive_criteria_v2.py --corpus data/research/rsi_run4/corpus.jsonl \
        --out data/research/rsi_run4/derivation_report.json \
        [--geometry data/research/rsi_run3/rsi_geometry.npz] \
        [--base-seed 20260820]

Exit codes: 0 = criteria sealed (run 4 may be pre-registered);
2 = viability non-start (terminal INVIABLE — instrument-lane referral);
3 = sufficiency failure (extendable — the collector owns extension);
1 = structural error (bad corpus, constants mismatch, unfailable crit1).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from types import MappingProxyType

# --- §2.8 VERBATIM COPY (never import-aliased — the duplication is the point:
# the script and the library must agree independently, and the startup assert
# is the tripwire)
SCRIPT_CONSTANTS = MappingProxyType(
    {
        "alpha_crit2": 0.05,
        "alpha_crit3": 0.05,
        "s_min": 0.025,
        "n_gate_floor_per_arm": 30,
        "n_replicates": 1000,
        "n_pseudo_canaries_per_fold": 400,
        "min_gated_total": 600,
        "min_gated_per_stream": 250,
        "min_unique_triples": 300,
        "min_trajectories_per_stream": 48,
        "min_rounds": 3,
        "max_rounds": 6,
        "composition_band_pp": 3.0,
        "relative_range_limit": 0.10,
        "concentration_cap": 0.25,
        "viability_floor_collection_passes": 5,
        "a5_ceiling_k": 4,
        "a5_n_band": (190, 200),
        "triple_round_decimals": 6,
    }
)

#: run-4 canary geometry (frozen: the run-3 design carried forward)
CANARY_K = 8
CANARY_H = 2

#: default base seed for every derived stochastic stream (recorded in the
#: report; the §2.8 seed rule — one master, BLAKE2b domain separation —
#: is implemented by the library functions this drives)
DEFAULT_BASE_SEED = 20260820


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--corpus", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--geometry", default="data/research/rsi_run3/rsi_geometry.npz")
    ap.add_argument("--base-seed", type=int, default=DEFAULT_BASE_SEED)
    args = ap.parse_args()

    from sibyl.research.rsi_experiment.a6_constants import A6_CONSTANTS
    from sibyl.research.rsi_experiment.corpus import Corpus, CorpusError
    from sibyl.research.rsi_experiment.derivation import (
        TERMINAL_INVIABLE,
        TERMINAL_UNSTABLE,
        derive,
    )
    from sibyl.research.rsi_experiment.state import ExperimentConfig

    # §2.7 tripwire: the embedded table and the library's canonical table
    # must agree exactly — a mismatch is a protocol deviation, never a warn.
    if dict(SCRIPT_CONSTANTS) != dict(A6_CONSTANTS):
        print("FATAL: SCRIPT_CONSTANTS != A6_CONSTANTS — §2.7 deviation", file=sys.stderr)
        return 1

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from rsi_build_geometry import load_geometry  # the run-3 loader, verbatim

    batch, geom = load_geometry(args.geometry)
    config = ExperimentConfig()

    try:
        corpus = Corpus.load(
            args.corpus,
            k_pairs=CANARY_K,
            h_blocks=CANARY_H,
            slots_per_block=config.slots_per_block,
        )
    except CorpusError as exc:
        print(f"FATAL: corpus refused: {exc}", file=sys.stderr)
        return 1

    report = derive(
        corpus,
        batch,
        geom,
        config,
        SCRIPT_CONSTANTS,
        k_pairs=CANARY_K,
        h_blocks=CANARY_H,
        base_seed=args.base_seed,
    )

    doc = report.as_dict()
    doc["provenance"] = {
        "script_sha256": _file_sha256(Path(__file__)),
        "geometry_sha256": _file_sha256(Path(args.geometry)),
        "base_seed": args.base_seed,
        "canary_k": CANARY_K,
        "canary_h": CANARY_H,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=2, default=str) + "\n")
    print(f"derivation report → {out}")

    if report.terminal_finding == TERMINAL_INVIABLE:
        print(f"TERMINAL: {TERMINAL_INVIABLE} — run 4 does not launch", file=sys.stderr)
        return 2
    if report.terminal_finding == TERMINAL_UNSTABLE:
        print(
            f"TERMINAL: {TERMINAL_UNSTABLE} — sufficiency failed AT the "
            "feasible-scale cap; no legal extension exists",
            file=sys.stderr,
        )
        return 2
    if report.sealed_criteria is None:
        failed = [n for n, c in report.checks.items() if not c["ok"]]
        print(f"sufficiency failed: {failed} — extend per §2.1", file=sys.stderr)
        return 3
    print(
        "criteria SEALED; certificate issued — run-4 pre-registration may cite "
        "this report (the certificate governs BLOCK 1 eligibility, §2.6; it "
        "never blocks the run-4 canary itself)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
