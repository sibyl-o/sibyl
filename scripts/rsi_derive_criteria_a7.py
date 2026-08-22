#!/usr/bin/env python
"""A7 frozen derivation driver — the single deterministic function
sealed corpus → {forms, bar + BarCertificate, viability, band, ceilings,
crit1/2/3 + replicates + A5} (amendment
docs/preregistration/DRAFT-2026-08-21-instrument-lane-amendment-a7.md,
operator-signed 2026-08-21 12:12 EDT; §5 step 2).

FREEZE CONTRACT: this file's sha256 (with the library modules it drives —
a7_constants / a7_corpus / a7_bar / a7_sufficiency / a7_derive /
a7_criteria / a7_replicates) is recorded in the A7 freeze record BEFORE
any calibration call. The verdict is a pure function of (sealed corpus,
this code, base seed). Any post-freeze change is a protocol deviation
applicable only to a later lineage.

SCRIPT_CONSTANTS below is a VERBATIM copy of the signed table; startup
asserts equality with the library's canonical A7_CONSTANTS — a mismatch
aborts before any computation (fail-closed).

Usage:
    rsi_derive_criteria_a7.py --corpus data/research/rsi_run4_a7/corpus_sealed.jsonl \
        --out data/research/rsi_run4_a7/derivation_report.json \
        --expected-rounds 3 \
        [--geometry data/research/rsi_run3/rsi_geometry.npz] \
        [--base-seed 20260828]

Exit codes: 0 = criteria SEALED (BarCertificate issued; run 4 may be
pre-registered); 2 = TERMINAL (non-powerable / criteria-unstable — no
legal extension); 3 = extend (count/composition floors unmet below the
cap — the collector owns extension); 1 = structural error (bad corpus,
constants mismatch, machinery gap — never a verdict).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import asdict
from pathlib import Path
from types import MappingProxyType
from typing import Any

# --- VERBATIM COPY of the signed table (never import-aliased — the
# duplication is the point: script and library must agree independently,
# and the startup assert is the tripwire)
SCRIPT_CONSTANTS: MappingProxyType[str, Any] = MappingProxyType(
    {
        "alpha_pass": 0.10,
        "yoked_truth_noise_diagnostic": True,
        "a_own_stream": True,
        "proximity_min_nats": 1e-3,
        "near_ring_multiple": 2.0,
        "bucket_edge_m3_bits": -0.01,
        "bucket_edge_m2_bits": -0.1,
        "min_ref_gated": 300,
        "min_bar_training_blocks": 40,
        "min_validation_blocks_per_stream": 20,
        "partition_train_to_validation": (2, 1),
        "tie_mass_ceiling_floor": 3,
        "block_slots": 20,
        "master_seed": 20260828,
        "streams": ("f", "a_null", "a_own"),
        "top_bucket_concentration_cap": 0.50,
        "duplicate_share_ceiling": 0.50,
        "abstain_share_ceiling": 0.50,
        "invalid_share_ceiling": 0.10,
        "near_ring_pass_ceiling": 0.50,
        "a_null_overflow_ceiling": 0.10,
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
        "canary_k": 8,
        "canary_h": 2,
    }
)

#: default base seed for every derived stochastic stream (recorded in the
#: report; BLAKE2b domain separation is implemented by the library)
DEFAULT_BASE_SEED = 20260828

#: the run-3 frozen geometry artifact's sha256 — pinned HERE too (round 24,
#: Grok): this script is operator-invocable standalone, so it must refuse a
#: foreign geometry itself, never rely on the driver's pin
FROZEN_GEOMETRY_SHA256 = "73e15603f4c38ed219fe14c80e65f7303763a49e0bb49d219cdd5f790bced83f"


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
    ap.add_argument("--expected-rounds", type=int, required=True)
    ap.add_argument("--geometry", default="data/research/rsi_run3/rsi_geometry.npz")
    ap.add_argument("--base-seed", type=int, default=DEFAULT_BASE_SEED)
    args = ap.parse_args()

    from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
    from sibyl.research.rsi_experiment.a7_corpus import A7CorpusError
    from sibyl.research.rsi_experiment.a7_criteria import make_a7_criteria_hook
    from sibyl.research.rsi_experiment.a7_derive import A7DeriveStructural, derive_a7

    # tripwire: the embedded table and the library's canonical table must
    # agree exactly — a mismatch is a protocol deviation, never a warn
    if dict(SCRIPT_CONSTANTS) != dict(A7_CONSTANTS):
        print("FATAL: SCRIPT_CONSTANTS != A7_CONSTANTS — protocol deviation", file=sys.stderr)
        return 1

    geo_sha = _file_sha256(Path(args.geometry))
    if geo_sha != FROZEN_GEOMETRY_SHA256:
        print(
            f"GEOMETRY MISMATCH: {args.geometry}\n  want {FROZEN_GEOMETRY_SHA256}"
            f"\n  got  {geo_sha}",
            file=sys.stderr,
        )
        return 1

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from rsi_build_geometry import load_geometry  # the run-3 loader, verbatim

    batch, geom = load_geometry(args.geometry)
    k = int(SCRIPT_CONSTANTS["canary_k"])
    h = int(SCRIPT_CONSTANTS["canary_h"])
    spb = int(SCRIPT_CONSTANTS["block_slots"])

    hook = make_a7_criteria_hook(batch=batch, geom=geom, base_seed=args.base_seed)
    # criteria-hook structural raises (unfailable crit1, broken
    # exchangeability) are DELIBERATELY not caught (round 24, four legs: a
    # broad RuntimeError catch would relabel arbitrary bugs as "criteria
    # machinery") — an unhandled exception exits nonzero with a full
    # traceback, which the driver routes as structural exactly like a
    # caught one, but with the diagnosis intact
    try:
        report = derive_a7(
            args.corpus,
            k_pairs=k,
            h_blocks=h,
            slots_per_block=spb,
            expected_rounds=args.expected_rounds,
            master_seed=int(SCRIPT_CONSTANTS["master_seed"]),
            criteria_hook=hook,
        )
    except A7CorpusError as exc:
        print(f"FATAL: corpus refused: {exc}", file=sys.stderr)
        return 1
    except A7DeriveStructural as exc:
        print(f"FATAL: structural: {exc}", file=sys.stderr)
        return 1

    doc = {
        "verdict": report.verdict,
        "checks": [asdict(c) if not isinstance(c, dict) else c for c in report.checks],
        "extension_reasons": report.extension_reasons,
        "terminal_finding": report.terminal_finding,
        "certificate": None if report.certificate is None else asdict(report.certificate),
        "criteria": report.criteria,
        "provenance": {
            "script_sha256": _file_sha256(Path(__file__)),
            "corpus_sha256": _file_sha256(Path(args.corpus)),
            "geometry_sha256": _file_sha256(Path(args.geometry)),
            "base_seed": args.base_seed,
            "expected_rounds": args.expected_rounds,
            "canary_k": k,
            "canary_h": h,
            "block_slots": spb,
        },
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=2, default=str) + "\n")
    print(f"derivation report → {out}")

    if report.verdict == "terminal":
        print(f"TERMINAL: {report.terminal_finding} — run 4 does not launch", file=sys.stderr)
        return 2
    if report.verdict == "extend":
        print(f"extend per count floors: {report.extension_reasons}", file=sys.stderr)
        return 3
    if report.verdict != "sealed":  # pragma: no cover — spine contract
        print(f"FATAL: unknown verdict {report.verdict!r}", file=sys.stderr)
        return 1
    print(
        "criteria SEALED; BarCertificate issued — run-4 pre-registration may "
        "cite this report (the A5 certificate governs block-1 eligibility; it "
        "never blocks the run-4 canary itself)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
