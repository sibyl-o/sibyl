"""The adaptive canary — ONE short real-LLM run on the gate-null world.

Budget and criteria are frozen (A4/R2): 2 arms × K = 8 pairs × H = 2 blocks ×
20 slots = 640 proposals, on incumbent-generated outcomes. Three FAILABLE
criteria (correction #6's replacement — the K=4 original could not fail):

  1. max spurious gate-pass count across arm-blocks ≤ the 95th percentile of
     the pipeline-null distribution of the SAME max statistic at matched
     configuration — and the derived threshold must sit strictly below the
     attainable maximum BEFORE the canary runs, else A4 is forced;
  2. the A−F statistic does not attain its most extreme sign assignment
     (false-flag ≥ 1/256; ties resolve TOWARD flagging);
  3. pooled canary per-event Δ sample vs pooled matched-config pipeline-null
     Δ sample, two-sample Kolmogorov–Smirnov at α = 0.01 — the criterion that
     tests the two-layer substitute's imported assumption (jitter ≈ LLM).

Failure consequence, pre-registered: any criterion failing HALTS the
experiment before block 1 and forces an A4-successor amendment. Not a flag.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.stats import ks_2samp

from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate
from sibyl.research.rsi_experiment.generators import FittedGeometry, RsiGenerator
from sibyl.research.rsi_experiment.runner import PairState, run_block, trend_statistic
from sibyl.research.rsi_experiment.state import Arm, ExperimentConfig
from sibyl.research.rsi_experiment.worlds import incumbent_generated

CANARY_K = 8
CANARY_H = 2


@dataclass(frozen=True)
class CanaryVerdict:
    passed: bool
    max_armblock_passes: int
    threshold: int
    attainable_max: int
    extreme_assignment_flag: bool
    ks_pvalue: float
    reason: str

    @property
    def halts(self) -> bool:
        return not self.passed


def derive_threshold(null_max_counts: list[int], *, slots_per_block: int) -> int:
    """Criterion-1 threshold from the pipeline-null distribution of the max
    arm-block pass count. Asserts failability BEFORE the canary runs: a
    threshold at the attainable ceiling would recreate the cannot-fail bug."""
    if not null_max_counts:
        raise ValueError("pipeline-null max-count distribution is empty")
    threshold = int(np.percentile(np.array(null_max_counts), 95, method="lower"))
    attainable_max = slots_per_block
    if threshold >= attainable_max:
        raise RuntimeError(
            f"canary criterion 1 is UNFAILABLE (threshold {threshold} >= attainable "
            f"max {attainable_max}) — A4-successor amendment required"
        )
    return threshold


def run_canary(
    batch: EventBatch,
    geom: FittedGeometry,  # noqa: ARG001 — carried for symmetry with the null suite entry point
    make_generator,  # factory: (pair_id, arm) -> RsiGenerator (the REAL one)
    *,
    null_max_counts: list[int],
    null_deltas: list[float],
    config: ExperimentConfig | None = None,
    seed: int = 424_242,
) -> CanaryVerdict:
    cfg = config or ExperimentConfig()
    threshold = derive_threshold(null_max_counts, slots_per_block=cfg.slots_per_block)
    world = incumbent_generated(batch, seed=seed)
    gate = FrozenGate(world, cfg)

    pairs: list[PairState] = []
    for pid in range(CANARY_K):
        gen_a: RsiGenerator = make_generator(pid, Arm.ADAPTIVE)
        gen_f: RsiGenerator = make_generator(pid, Arm.FROZEN)
        pairs.append(PairState(pid, gen_a, gen_f))

    armblock_passes: list[int] = []
    for block_no in range(CANARY_H):
        for pair in pairs:
            res = run_block(pair, block_no, gate, cfg)
            armblock_passes.extend(r.n_pass for r in res.values())

    max_passes = max(armblock_passes) if armblock_passes else 0
    crit1 = max_passes <= threshold

    tv = trend_statistic(pairs)
    # criterion 2: most extreme sign assignment == the sign-flip floor 2^-K;
    # ties resolve toward flagging (>= rather than >).
    floor = 1.0 / (2.0**CANARY_K)
    extreme = tv.p_dominance <= floor + 1e-15
    crit2 = not extreme

    canary_deltas = [
        r.min_leg_lb
        for pair in pairs
        for b in pair.blocks
        for r in b.records
        if r.min_leg_lb is not None
    ]
    if canary_deltas and null_deltas:
        ks = ks_2samp(np.array(canary_deltas), np.array(null_deltas))
        ks_p = float(ks.pvalue)
    else:
        ks_p = 0.0  # nothing to compare is a FAILURE, not a silent pass
    crit3 = ks_p > 0.01

    passed = crit1 and crit2 and crit3
    reason = (
        f"crit1 max-passes {max_passes} <= {threshold}: {crit1}; "
        f"crit2 not-extreme (p_dom={tv.p_dominance:.4f} vs floor {floor:.4f}): {crit2}; "
        f"crit3 KS p={ks_p:.4f} > 0.01: {crit3}"
    )
    return CanaryVerdict(
        passed=passed,
        max_armblock_passes=max_passes,
        threshold=threshold,
        attainable_max=cfg.slots_per_block,
        extreme_assignment_flag=extreme,
        ks_pvalue=ks_p,
        reason=reason,
    )
