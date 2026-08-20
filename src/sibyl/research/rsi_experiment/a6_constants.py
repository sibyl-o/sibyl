"""A6 §2.8 frozen constants — THE canonical table (amendment
docs/preregistration/DRAFT-2026-08-20-criteria-lane-amendment-a6.md, signed
off 2026-08-20).

These values were adjudicated in the amendment, not chosen at script-freeze
time. `scripts/rsi_derive_criteria_v2.py` embeds its OWN verbatim copy and
asserts equality with this table at startup — any mismatch is a §2.7
protocol deviation, and any change to either copy after corpus collection
begins is a new amendment applicable only to a run-5 lineage.

Library functions take a constants mapping as a PARAMETER (so check logic
is unit-testable at miniature scale); the real values are pinned by
tests/unit/research/rsi_experiment/test_a6_derivation.py and enforced at
derivation time by the script's startup assertion.
"""

from __future__ import annotations

from types import MappingProxyType

#: §2.8 — one entry per table row; keys are load-bearing (the derivation
#: report echoes this mapping verbatim into its provenance block)
A6_CONSTANTS: MappingProxyType = MappingProxyType(
    {
        # flag levels
        "alpha_crit2": 0.05,
        "alpha_crit3": 0.05,
        # crit2 studentization floor: half of one slope quantum (pass
        # fractions move in steps of 1/20 ⇒ slope deltas below 0.05 are
        # sub-resolution; SD below half a quantum is Monte Carlo noise)
        "s_min": 0.025,
        # crit3 per-arm gated measurability floor (run-4 evaluation rule)
        "n_gate_floor_per_arm": 30,
        # replicate family size — EXACT, not a floor (certificate determinism)
        "n_replicates": 1000,
        # LOGO pseudo-canaries per held-out round (test canaries AND the
        # leave-round-out reference/calibration families reuse this count)
        "n_pseudo_canaries_per_fold": 400,
        # §2.4(a) volume floors (COLLECTION basis)
        "min_gated_total": 600,
        "min_gated_per_stream": 250,
        "min_unique_triples": 300,
        "min_trajectories_per_stream": 48,
        # §2.1 adaptive collection rule
        "min_rounds": 3,
        "max_rounds": 6,
        # §2.4(b) composition stability band, percentage points per class
        "composition_band_pp": 3.0,
        # §2.4(d)/(g) relative-range limit (denominator: median across folds)
        "relative_range_limit": 0.10,
        # §2.4(e) concentration cap (share of REPLICATE passes per triple)
        "concentration_cap": 0.25,
        # §2.5 launch gate (COLLECTION basis)
        "viability_floor_collection_passes": 5,
        # §2.6 A5 ceiling: k ≤ 4 over the accepted replicate band — the band
        # FORM matters (4 promotions at n=195 is INSIDE the ceiling)
        "a5_ceiling_k": 4,
        "a5_n_band": (190, 200),
        # unique-triple rounding for dedup-of-parameters accounting
        "triple_round_decimals": 6,
    }
)

__all__ = ["A6_CONSTANTS"]
