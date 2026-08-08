"""The pipeline-null suite: 200 exchangeable + 1 invariance per world × 3
worlds, zero LLM calls — the instrument calibration that must pass before
block 1 (A3-3 as amended by R2/A4).

Decision rules, exact and PER WORLD (frozen; each verified against its own
arithmetic in the pre-reg):

  incumbent-generated   false promotions ≤ 4/200 exchangeable (CP one-sided
                        95% upper 0.0452 < 0.05); full-decision-rule
                        rejections ≤ 4/200; mean A−F slope 95% CI ∋ 0.
  shuffled-labels       trend rules only; promotion COUNT reported (a
                        promotion here can be legitimate — marginal-hugging).
  truth-noise-market    diagnostics; trend rules.

The invariance replicate (1 per world, shared generator stream) has its own
binary assertion: per-pair deltas exactly zero, zero promotions — and a
promotion inside it is a harness bug that HALTS everything, never a count.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

import numpy as np

from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate
from sibyl.research.rsi_experiment.generators import (
    FittedGeometry,
    NullJitterGenerator,
)
from sibyl.research.rsi_experiment.runner import PairState, run_block, trend_statistic
from sibyl.research.rsi_experiment.state import Arm, ExperimentConfig
from sibyl.research.rsi_experiment.worlds import GATE_NULL_WORLD, WORLDS


class HarnessBug(RuntimeError):
    """The invariance replicate promoted — the machinery itself is broken."""


@dataclass
class WorldSuiteResult:
    world: str
    n_replicates: int = 0
    false_promotions: int = 0  # replicates containing ≥1 PASS (gate-null world)
    rule_rejections: int = 0  # replicates where the FULL IUT decision fired
    slope_deltas: list[float] = field(default_factory=list)  # mean A−F slope per replicate
    promotion_count_reported: int = 0  # non-gating worlds: raw pass count

    def verdict(self, *, is_gate_null: bool) -> tuple[bool, str]:
        arr = np.array(self.slope_deltas) if self.slope_deltas else np.zeros(1)
        se = float(arr.std(ddof=1) / np.sqrt(len(arr))) if len(arr) > 1 else 0.0
        ci_ok = abs(float(arr.mean())) <= 1.96 * se if se > 0 else True
        parts = [f"slope CI ∋ 0: {ci_ok}"]
        ok = ci_ok and self.rule_rejections <= 4
        parts.append(
            f"full-rule rejections {self.rule_rejections}/200 ≤ 4: {self.rule_rejections <= 4}"
        )
        if is_gate_null:
            ok = ok and self.false_promotions <= 4
            parts.append(
                f"false promotions {self.false_promotions}/200 ≤ 4: {self.false_promotions <= 4}"
            )
        else:
            parts.append(f"promotions REPORTED: {self.promotion_count_reported}")
        return ok, "; ".join(parts)


def _replicate(
    batch: EventBatch,
    geom: FittedGeometry,
    config: ExperimentConfig,
    *,
    rep_seed: int,
    k_pairs: int,
    h_blocks: int,
    shared_stream: bool,
) -> tuple[list[PairState], int]:
    """One replicate: K pairs × H blocks of the null generator through the
    full machinery. Returns the pair states and the total PASS count."""
    gate = FrozenGate(batch, config)
    cfg = ExperimentConfig(
        **{
            **config.__dict__,
            "master_seed": config.master_seed ^ (rep_seed * 0x9E3779B1 & 0xFFFFFFFF),
        }
    )
    pairs = [
        PairState(pid, NullJitterGenerator(geom), NullJitterGenerator(geom))
        for pid in range(k_pairs)
    ]
    passes = 0
    for block_no in range(h_blocks):
        for pair in pairs:
            res = run_block(pair, block_no, gate, cfg, shared_stream=shared_stream)
            passes += sum(r.n_pass for r in res.values())
    return pairs, passes


def run_world_suite(
    batch: EventBatch,
    geom: FittedGeometry,
    world: str,
    *,
    config: ExperimentConfig | None = None,
    n_replicates: int = 200,
    k_pairs: int = 2,
    h_blocks: int = 2,
    base_seed: int = 0,
    progress: bool = False,
) -> WorldSuiteResult:
    """200 exchangeable replicates + 1 invariance run for one world.

    Replicate scale (K=2, H=2) is the calibration configuration: what is
    being sized is the GATE + machinery false-fire rate per replicate, not
    the full experiment's power. Seeds are derived, never reused across
    replicates or worlds.
    """
    cfg = config or ExperimentConfig()
    make_world = WORLDS[world]
    result = WorldSuiteResult(world=world)

    # -- the invariance replicate, FIRST: if the machinery is broken, halt now
    inv_batch = make_world(batch, seed=base_seed + 999_983)
    inv_pairs, inv_passes = _replicate(
        inv_batch,
        geom,
        cfg,
        rep_seed=999_983,
        k_pairs=k_pairs,
        h_blocks=h_blocks,
        shared_stream=True,
    )
    for pair in inv_pairs:
        a = [b.pass_fraction for b in pair.blocks if b.arm is Arm.ADAPTIVE]
        f = [b.pass_fraction for b in pair.blocks if b.arm is Arm.FROZEN]
        if any(abs(x - y) > 0 for x, y in zip(a, f)):
            raise HarnessBug(f"invariance replicate: arm deltas nonzero in world {world}")
    if inv_passes > 0:
        raise HarnessBug(f"invariance replicate PROMOTED in world {world} — halting")

    rng = random.Random(base_seed)
    for rep in range(n_replicates):
        wseed = rng.randrange(1 << 30)
        wbatch = make_world(batch, seed=wseed)
        pairs, passes = _replicate(
            wbatch,
            geom,
            cfg,
            rep_seed=rep + 1,
            k_pairs=k_pairs,
            h_blocks=h_blocks,
            shared_stream=False,
        )
        result.n_replicates += 1
        if world == GATE_NULL_WORLD and passes > 0:
            result.false_promotions += 1
        result.promotion_count_reported += passes
        tv = trend_statistic(pairs)
        if tv.significant(alpha=cfg.obf_final_alpha):
            result.rule_rejections += 1
        deltas = tv.per_pair_delta
        result.slope_deltas.append(sum(deltas) / len(deltas) if deltas else 0.0)
        if progress and rep % 20 == 19:
            print(
                f"  [{world}] rep {rep + 1}/{n_replicates}: "
                f"promo-reps={result.false_promotions} rule-rej={result.rule_rejections}",
                flush=True,
            )
    return result
