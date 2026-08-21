"""A7 frozen constants — the operator-signed sign-off surface, verbatim.

Amendment: ``docs/preregistration/DRAFT-2026-08-21-instrument-lane-
amendment-a7.md`` (IN FORCE, operator-signed 2026-08-21 12:12 EDT;
A7-Q1 α_pass = 0.10, A7-Q2 yoked diagnostic ON, A7-Q3 a_own accepted).

Everything here is a constant of the A7 lineage the moment the freeze
record is written. The table deliberately RESTATES every carried A6 value
rather than importing it, so a later A6 edit can never silently move an
A7 constant — the derive script asserts equality against its own embedded
copy at startup, exactly like the A6 pattern.
"""

from __future__ import annotations

import math
from types import MappingProxyType

#: the operator-signed surface + carried A6 §2.8 values (restated verbatim)
A7_CONSTANTS: MappingProxyType = MappingProxyType(
    {
        # ---- A7 sign-off surface (2026-08-21 12:12 EDT) ----
        "alpha_pass": 0.10,  # A7-Q1
        "yoked_truth_noise_diagnostic": True,  # A7-Q2 (η frozen at freeze)
        "a_own_stream": True,  # A7-Q3
        # ---- measurement-lane score + eligibility ----
        "proximity_min_nats": 1e-3,  # §2.3 ring
        "near_ring_multiple": 2.0,  # the 2× annulus for ceiling + robustness
        "bucket_edge_m3_bits": -0.01,  # m3: S >= -0.01 (boundary in)
        "bucket_edge_m2_bits": -0.1,  # m2: -0.1 <= S < -0.01 (boundary in)
        # ---- bar + partition (§2.2) ----
        "min_ref_gated": 300,  # ring-eligible gated slots in bar-training
        "min_bar_training_blocks": 40,
        "min_validation_blocks_per_stream": 20,
        "partition_train_to_validation": (2, 1),
        "tie_mass_ceiling_floor": 3,  # ceiling = max(0.02, 3 / n_ref)
        # ---- collection design (§2.6) ----
        "block_slots": 20,  # world redraw grain; trajectory = 2 blocks
        "master_seed": 20260828,
        "streams": ("f", "a_null", "a_own"),
        # ---- saturation ceilings (§2.7) ----
        "top_bucket_concentration_cap": 0.50,
        "duplicate_share_ceiling": 0.50,
        "abstain_share_ceiling": 0.50,
        "invalid_share_ceiling": 0.10,
        "near_ring_pass_ceiling": 0.50,
        "a_null_overflow_ceiling": 0.10,
        # ---- carried A6 §2.8 values (restated, not imported) ----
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

#: §2.4 v2.1 — every token rendering occupies IDENTICAL byte width, and the
#: frozen-arm sentinel matches it, so the prompt envelope is byte-identical
#: across arms modulo the token-value bytes. Panel round 12 (6 legs
#: convergent): punctuation padding is tokenizer-hostile (char width is not
#: token width; '.'-runs merge across adjacent renderings; a bare
#: dictionary word is the structural odd-one-out) — the scheme is uniform
#: 4-byte UPPERCASE ALPHA CODES, zero padding characters, sentinel
#: included: one structural class for all six surface strings. P6's
#: prompt-envelope artifact still verifies token-count stability in
#: context (best-effort against the production tokenizer, fallback
#: documented) — this scheme minimizes what that check must absorb.
FEED_TOKEN_WIDTH = 4
TOKEN_RENDERINGS: MappingProxyType = MappingProxyType(
    {
        "m1": "MRG1",
        "m2": "MRG2",
        "m3": "MRG3",
        "duplicate": "DUPE",
        "ineligible": "INEL",
    }
)
SENTINEL_TOKEN = "NONE"  # frozen/f arm: token field carries no information


def margin_bucket(s_bits: float) -> str:
    """§2.4 frozen absolute bucket edges on S (bits/event). Boundary
    semantics pinned by test: S == -0.01 is m3; S == -0.1 is m2."""
    if not math.isfinite(s_bits):
        raise ValueError(f"margin_bucket: non-finite S {s_bits!r}")
    if s_bits >= A7_CONSTANTS["bucket_edge_m3_bits"]:
        return "m3"
    if s_bits >= A7_CONSTANTS["bucket_edge_m2_bits"]:
        return "m2"
    return "m1"
