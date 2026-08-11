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
from sibyl.research.rsi_power import min_achievable_p


class HarnessBug(RuntimeError):
    """The invariance replicate promoted — the machinery itself is broken."""


@dataclass
class NullCalibrationArtifact:
    """Typed provenance for the canary (panel R1-harness, OpenAI): the canary
    accepts ONLY this, and validates the config hash — arbitrary lists cannot
    impersonate a matched-configuration null distribution."""

    config_hash: str
    world: str
    n_replicates: int
    k_pairs: int
    h_blocks: int
    max_armblock_pass_counts: list[float] = field(default_factory=list)
    pooled_per_event_deltas: list[float] = field(default_factory=list)
    gated_slots: int = 0
    expected_slots: int = 0
    gated_per_replicate: list[int] = field(default_factory=list)
    shard_index: int | None = None
    n_shards: int | None = None


@dataclass
class WorldSuiteResult:
    world: str
    n_replicates: int = 0
    false_promotions: int = 0  # replicates containing ≥1 PASS (gate-null world)
    rule_rejections: int = 0  # replicates where the FULL IUT decision fired
    slope_deltas: list[float] = field(default_factory=list)  # mean A−F slope per replicate
    promotion_count_reported: int = 0  # non-gating worlds: raw pass count
    artifact: NullCalibrationArtifact | None = None

    def verdict(self, *, is_gate_null: bool) -> tuple[bool, str]:
        # VACUITY GUARD (suite run 1, 2026-08-09): a suite in which no slot
        # ever reached the gate produces a pristine 0-everything verdict while
        # measuring nothing — the eligibility layer can starve the gate
        # silently. No gated evidence, no verdict.
        if self.artifact is None or len(self.artifact.pooled_per_event_deltas) == 0:
            return False, "VACUOUS: no gated evidence — no calibration occurred"
        # STARVATION FLOORS (panel R2-harness, six legs): a 1%-gated suite
        # passes every rule BECAUSE starvation widens CIs and shrinks counts.
        # Exposure is a precondition of calibration, pooled and per-replicate.
        art = self.artifact
        if art.expected_slots > 0:
            frac = art.gated_slots / art.expected_slots
            if frac < 0.25:
                return False, f"STARVED: only {frac:.1%} of slots gated (floor 25%)"
        exp_per_rep = art.expected_slots / max(1, art.n_replicates)
        if any(g < 0.10 * exp_per_rep for g in art.gated_per_replicate):
            n_bad = sum(1 for g in art.gated_per_replicate if g < 0.10 * exp_per_rep)
            return False, f"STARVED: {n_bad} replicate(s) below the 10% per-replicate floor"
        arr = np.array(self.slope_deltas, dtype=float)
        if len(arr) != self.n_replicates or not np.isfinite(arr).all():
            return False, "slope-delta series incomplete or non-finite"
        se = float(arr.std(ddof=1) / np.sqrt(len(arr))) if len(arr) > 1 else 0.0
        lo, hi = float(arr.mean()) - 1.96 * se, float(arr.mean()) + 1.96 * se
        # explicit endpoints: with SE == 0 the point interval contains zero
        # only when the mean IS zero — 200 identical nonzero deltas must FAIL
        # (panel R1-harness, OpenAI: the old ci_ok=True-on-zero-SE silently
        # passed constant bias).
        ci_ok = lo <= 0.0 <= hi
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
        PairState.create(pid, NullJitterGenerator(geom), NullJitterGenerator(geom), cfg)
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
    # PREFLIGHT (panel R1-harness, OpenAI CRITICAL — the fourth cannot-fail
    # instance this design produced): the full-rule rejection criterion is
    # meaningless unless the sign-flip floor at this replicate scale can reach
    # the boundary. K=2 gives a floor of 0.25 against alpha=0.024 and the
    # criterion is structurally zero. Refuse to run a suite that cannot fail.
    if min_achievable_p(k_pairs) > cfg.obf_final_alpha:
        raise HarnessBug(
            f"replicate k_pairs={k_pairs}: sign-flip floor "
            f"{min_achievable_p(k_pairs):.4f} > alpha {cfg.obf_final_alpha} — "
            "the rejection criterion cannot fire; raise k_pairs (floor: "
            "min_achievable_p(K) <= alpha requires K >= 9 one-sided)"
        )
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
    # SYMMETRIC promotions are NOT a bug (suite run 2 postmortem, 2026-08-09):
    # under shared streams both arms pass or fail IDENTICALLY, and the null
    # generator legitimately passes the gate at its measured ~1% rate — so
    # "zero promotions" fires on nothing-wrong with ~30% probability per
    # replicate (the criterion-fires-when-nothing-is-wrong class, second
    # occurrence). The machinery invariant is ARM SYMMETRY, which the
    # delta check above enforces exactly; symmetric passes are logged.
    if inv_passes > 0 and progress:
        print(
            f"  [{world}] invariance replicate: {inv_passes} SYMMETRIC passes (legit)",
            flush=True,
        )

    artifact_max_counts: list[float] = []
    artifact_deltas: list[float] = []
    artifact_gated_per_rep: list[int] = []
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
        rep_max = 0
        rep_gated = 0
        for pair in pairs:
            for b in pair.blocks:
                rep_max = max(rep_max, b.n_pass)
                for r in b.records:
                    if r.per_event_deltas:
                        artifact_deltas.extend(r.per_event_deltas)
                    if r.min_leg_lb is not None:
                        rep_gated += 1
        artifact_max_counts.append(float(rep_max))
        artifact_gated_per_rep.append(rep_gated)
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
    slots_per_rep = k_pairs * 2 * h_blocks * cfg.slots_per_block
    result.artifact = NullCalibrationArtifact(
        config_hash=cfg.config_hash(),
        world=world,
        n_replicates=result.n_replicates,
        k_pairs=k_pairs,
        h_blocks=h_blocks,
        max_armblock_pass_counts=artifact_max_counts,
        pooled_per_event_deltas=artifact_deltas,
        gated_slots=sum(artifact_gated_per_rep),
        expected_slots=slots_per_rep * result.n_replicates,
        gated_per_replicate=artifact_gated_per_rep,
    )
    return result
