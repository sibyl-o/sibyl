"""The pipeline-null suite: 200 exchangeable + 1 invariance per world × 3
worlds, zero LLM calls — the instrument calibration that must pass before
block 1 (A3-3 as amended by R2/A4).

Decision rules, exact and PER WORLD (frozen as amended by A5 / #1782 item 10
— the false-promotion criterion binds at the DECISION level, because the
slot-level ceiling was structurally unsatisfiable given the gate's own frozen
per-evaluation pass rate × ~580 gated slots/replicate; the pre-reg's CP
derivation described the decision-level object):

  incumbent-generated   DECISION-LEVEL false promotions ≤ 4/200-scaled
                        exchangeable (replicates where the A-favoring IUT
                        fired at the final OBF boundary; CP one-sided 95%
                        upper 0.0452 < 0.05); F-favoring rejections (the
                        paired-deltas mirror) ≤ the SAME 4/200-scaled
                        ceiling; mean A−F slope 95% CI ∋ 0; pooled slot-level
                        pass PREVALENCE: one-sided 95% lower CP bound of
                        passes/gated ≤ the config's per-evaluation design
                        target. Replicates containing ≥1 slot-level gate pass
                        are REPORTED as a diagnostic
                        (`replicates_with_gate_pass`), never gated.
  shuffled-labels       trend rules only; promotion COUNT reported (a
                        promotion here can be legitimate — marginal-hugging).
  truth-noise-market    diagnostics; trend rules.

The invariance replicate (1 per world, shared generator stream) has its own
binary assertion: per-pair deltas exactly zero — and a nonzero delta inside
it is a harness bug that HALTS everything, never a count. Symmetric passes
are legitimate and recorded (`inv_symmetric_passes`).
"""

from __future__ import annotations

import hashlib
import math
import random
from dataclasses import dataclass, field

import numpy as np

from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate
from sibyl.research.rsi_experiment.generators import (
    FittedGeometry,
    NullJitterGenerator,
)
from sibyl.research.rsi_experiment.runner import PairState, run_block, trend_statistic
from sibyl.research.rsi_experiment.state import Arm, ExperimentConfig, HarnessBug
from sibyl.research.rsi_experiment.worlds import WORLDS
from sibyl.research.rsi_power import min_achievable_p

__all__ = [
    "HarnessBug",  # re-export: the class moved to state (#1782 F10) — API unchanged
    "NullCalibrationArtifact",
    "WorldSuiteResult",
    "cp_lower_bound",
    "exposure_floor_failure",
    "file_sha256",
    "machinery_seed",
    "run_world_suite",
]

#: the invariance replicate's machinery seed — deliberately CONSTANT across
#: shards (same machinery, different world draw), and therefore EXEMPT from
#: the machinery-seed uniqueness rule (#1782 item 12c)
INVARIANCE_REP_SEED = 999_983

#: the ONE geometry-artifact path the shard drivers and the canary share
#: (#1792 panel: single-sourced so the hash-verified file and the loaded
#: file can never silently be two different paths)
# DURABLE, not /tmp: gmk's /tmp is tmpfs and night 2's entire artifact set
# (plus ~21h of compute) lived one reboot from oblivion (A5-2). Paths are not
# config-hash-covered, so this changes no frozen quantity.
DEFAULT_GEOMETRY_PATH = "data/research/rsi_run3/rsi_geometry.npz"


def machinery_seed(*, base_seed: int, world: str, rep_index: int) -> int:
    """Machinery-stream seed for one EXCHANGEABLE replicate (#1782 RC1 /
    item 12a): a 64-bit BLAKE2b digest over the explicit tuple
    ``(base_seed, world, rep_index)``, where

    - ``base_seed`` is the SHARD identity (every shard runs a distinct
      base_seed, so no two shards can derive the same stream),
    - ``world`` separates the three synthetic worlds, and
    - ``rep_index`` separates replicates within one run.

    The old shard-independent ``rep + 1`` replayed the same ~n machinery
    streams on every shard; this derivation makes cross-shard reuse a
    ~2⁻⁶⁴-class hash collision, and pool-time validation hard-fails on any
    observed overlap regardless. The INVARIANCE replicate deliberately does
    NOT use this function: its machinery seed is the constant
    :data:`INVARIANCE_REP_SEED` on every shard (same machinery, different
    world — the cross-shard identity that lets a machinery defect reproduce
    shard-independently), and it is exempt from the uniqueness rule."""
    digest = hashlib.blake2b(
        f"rsi-machinery:{base_seed}:{world}:{rep_index}".encode(), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big")


def file_sha256(path: str) -> str:
    """sha256 of a file's raw bytes — the geometry provenance stamp (#1782
    F12): shard artifacts record the hash of the geometry npz they calibrated
    on, and pooling/canary refuse a mismatch."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cp_lower_bound(k: int, n: int, *, alpha: float = 0.05) -> float:
    """One-sided (1 − alpha) LOWER Clopper-Pearson bound for ``k`` successes
    in ``n`` trials — Beta(alpha; k, n − k + 1); 0.0 when k == 0.

    Invalid inputs RAISE (#1792 panel): silently returning 0.0 for k < 0,
    k > n, or positive counts with no trials would make a corrupted artifact
    trivially pass the prevalence bound."""
    if k < 0 or k > n or (n <= 0 and k > 0):
        raise ValueError(f"invalid Clopper-Pearson inputs: k={k}, n={n}")
    if k == 0:
        return 0.0
    from scipy.stats import beta as _beta

    return float(_beta.ppf(alpha, k, n - k + 1))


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
    #: symmetric gate passes inside the invariance replicate — legitimate
    #: under shared streams, recorded instead of print-only (#1782 F14)
    inv_symmetric_passes: int = 0
    #: DIAGNOSTIC (#1782 item 10 / A5): replicates containing ≥1 slot-level
    #: gate pass — reported, never gated; crit-1's input stays
    #: ``max_armblock_pass_counts``
    replicates_with_gate_pass: int = 0
    #: sha256 of the geometry npz these replicates ran on (#1782 F12);
    #: stamped by the shard driver, verified at pool + canary time
    geometry_sha256: str | None = None
    #: total slot-level gate PASSES across exchangeable replicates — the
    #: numerator of the prevalence check (#1782 item 11)
    slot_level_passes: int = 0
    #: per-gated-evaluation pass rate + its one-sided 95% lower CP bound,
    #: recorded for the artifact record (#1782 item 11); the verdict
    #: recomputes from the raw counts
    gated_pass_rate: float | None = None
    gated_pass_rate_lb95: float | None = None
    #: machinery-seed provenance (#1782 item 12b): the EXCHANGEABLE
    #: replicates' machinery seeds, in replicate order. Pool-time validation
    #: hard-fails on any cross-shard overlap. The invariance replicate's
    #: constant INVARIANCE_REP_SEED is deliberately NOT in this list — its
    #: cross-shard identity is by design and exempt from the uniqueness rule.
    machinery_seeds: list[int] = field(default_factory=list)


def exposure_floor_failure(
    artifact: NullCalibrationArtifact, config: ExperimentConfig
) -> str | None:
    """THE shared starvation predicate (#1782 F13), used by both the suite
    verdict and pool-time validation. "Gated" is the min_leg_lb-count
    predicate: a slot counts iff its record carried a ``min_leg_lb`` (i.e. it
    genuinely reached the gate), which is exactly what ``run_world_suite``
    accumulates into ``gated_slots``/``gated_per_replicate``. Floors are READ
    from the config (#1782 F6 — they are hash-covered knobs and must drive
    behavior). Returns a STARVED reason, or None if exposure clears."""
    if artifact.expected_slots > 0:
        frac = artifact.gated_slots / artifact.expected_slots
        if frac < config.min_gated_fraction_pooled:
            return (
                f"STARVED: only {frac:.1%} of slots gated "
                f"(floor {config.min_gated_fraction_pooled:.0%})"
            )
    exp_per_rep = artifact.expected_slots / max(1, artifact.n_replicates)
    floor = config.min_gated_fraction_replicate * exp_per_rep
    n_bad = sum(1 for g in artifact.gated_per_replicate if g < floor)
    if n_bad:
        return (
            f"STARVED: {n_bad} replicate(s) below the "
            f"{config.min_gated_fraction_replicate:.0%} per-replicate floor"
        )
    return None


@dataclass
class WorldSuiteResult:
    world: str
    n_replicates: int = 0
    #: DECISION-LEVEL (#1782 item 10 / A5): replicates where the full
    #: pre-registered PROMOTION decision fired — the A-favoring IUT
    #: significant at the final OBF boundary. The ≤ 4/200-scaled ceiling
    #: binds HERE; slot-level passes can no longer fail a suite.
    false_promotions: int = 0
    #: replicates where the F-FAVORING one-sided sign-flip over the SAME
    #: per-pair A−F delta series fired (`TrendVerdict.significant_mirror` —
    #: the paired-deltas mirror, NOT negated arm slopes; #1792 panel).
    #: Mutually exclusive with false_promotions by construction
    #: (p_dominance + p_f_dominance ≥ 1, alpha < 0.5).
    rule_rejections: int = 0
    #: DIAGNOSTIC, reported never gated: replicates containing ≥1 slot-level
    #: gate PASS (the quantity the old slot-level ceiling bound to)
    replicates_with_gate_pass: int = 0
    slope_deltas: list[float] = field(default_factory=list)  # mean A−F slope per replicate
    promotion_count_reported: int = 0  # non-gating worlds: raw pass count
    artifact: NullCalibrationArtifact | None = None

    def verdict(
        self, *, is_gate_null: bool, config: ExperimentConfig | None = None
    ) -> tuple[bool, str]:
        # Gate-null verdicts REQUIRE the run's own config (#1792 panel): a
        # silently-defaulted ExperimentConfig() would apply default floors and
        # a default prevalence target to a run frozen with different knobs.
        if is_gate_null and config is None:
            raise ValueError(
                "gate-null verdicts require the run's ExperimentConfig — pass config= explicitly"
            )
        cfg = config or ExperimentConfig()
        # VACUITY GUARD (suite run 1, 2026-08-09): a suite in which no slot
        # ever reached the gate produces a pristine 0-everything verdict while
        # measuring nothing — the eligibility layer can starve the gate
        # silently. No gated evidence, no verdict.
        if self.artifact is None or len(self.artifact.pooled_per_event_deltas) == 0:
            return False, "VACUOUS: no gated evidence — no calibration occurred"
        # STARVATION FLOORS (panel R2-harness, six legs): a 1%-gated suite
        # passes every rule BECAUSE starvation widens CIs and shrinks counts.
        # Exposure is a precondition of calibration, pooled and per-replicate;
        # floors come from the config (#1782 F6), predicate shared with
        # pool-time validation (#1782 F13).
        starved = exposure_floor_failure(self.artifact, cfg)
        if starved is not None:
            return False, starved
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
        # BOTH directional ceilings scale identically: ≤ 4/200, integer floor
        # (#1792 panel, Grok: a literal 4 is wrong at any n ≠ 200)
        allowed = (4 * self.n_replicates) // 200
        rej_ok = self.rule_rejections <= allowed
        ok = ci_ok and rej_ok
        parts.append(
            f"F-favoring rejections {self.rule_rejections}/{self.n_replicates} "
            f"≤ {allowed}: {rej_ok}"
        )
        if is_gate_null:
            fp_ok = self.false_promotions <= allowed
            ok = ok and fp_ok
            parts.append(
                f"DECISION-level false promotions {self.false_promotions}"
                f"/{self.n_replicates} ≤ {allowed}: {fp_ok}"
            )
            # PREVALENCE (#1782 item 11): crit-1 controls pass CONCENTRATION
            # (max per arm-block) but a defect scattering one false pass into
            # a different arm-block every replicate sails under it. The pooled
            # per-gated-evaluation pass rate must be consistent with the
            # gate's pre-registered per-evaluation design target: fail when
            # the one-sided 95% LOWER Clopper-Pearson bound exceeds it.
            # Numerator is the ARTIFACT's slot_level_passes — the single
            # source both this verdict and pooled artifacts carry (#1792 GLM).
            k, n = self.artifact.slot_level_passes, self.artifact.gated_slots
            rate = k / n if n else 0.0
            lb = cp_lower_bound(k, n)
            prev_ok = lb <= cfg.gate_design_pass_rate
            ok = ok and prev_ok
            parts.append(
                f"prevalence: slot pass-rate {rate:.4%} ({k}/{n} gated), "
                f"CP95 LB {lb:.4%} ≤ {cfg.gate_design_pass_rate:.0%}: {prev_ok}"
            )
            parts.append(
                f"replicates-with-gate-pass (REPORTED, non-gating): "
                f"{self.replicates_with_gate_pass}"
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
    # 64-bit odd-constant mix (a bijection mod 2^64): DISTINCT rep_seeds are
    # guaranteed distinct effective master_seeds — the 32-bit mask this
    # replaced could alias two 64-bit machinery seeds onto one stream.
    cfg = ExperimentConfig(
        **{
            **config.__dict__,
            "master_seed": config.master_seed
            ^ (rep_seed * 0x9E3779B97F4A7C15 & 0xFFFFFFFFFFFFFFFF),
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
    the full experiment's power.

    Seed policy (#1782 RC1 / item 12): each exchangeable replicate's world
    seed is drawn from the ``random.Random(base_seed)`` chain, and its
    machinery seed is :func:`machinery_seed` — a named 64-bit derivation over
    the explicit tuple ``(base_seed, world, rep_index)``, where ``base_seed``
    IS the shard identity. Machinery streams are therefore unique within a
    run and cannot repeat across shards with distinct base_seeds — unlike the
    old shard-independent ``rep_seed = rep + 1``, which GUARANTEED every
    shard replayed the same ~n machinery streams. Every exchangeable
    machinery seed is recorded on the artifact and pool-time validation
    hard-fails on cross-shard overlap. The ONE deliberate cross-shard
    constant is the invariance replicate's ``rep_seed =``
    :data:`INVARIANCE_REP_SEED`: same machinery on every shard, different
    world draw — which is exactly what lets a machinery defect reproduce
    shard-independently; it is exempt from the uniqueness rule.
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
    # (its machinery seed is the deliberate cross-shard CONSTANT — item 12c)
    inv_batch = make_world(batch, seed=base_seed + INVARIANCE_REP_SEED)
    inv_pairs, inv_passes = _replicate(
        inv_batch,
        geom,
        cfg,
        rep_seed=INVARIANCE_REP_SEED,
        k_pairs=k_pairs,
        h_blocks=h_blocks,
        shared_stream=True,
    )
    for pair in inv_pairs:
        a = [b.pass_fraction for b in pair.blocks if b.arm is Arm.ADAPTIVE]
        f = [b.pass_fraction for b in pair.blocks if b.arm is Arm.FROZEN]
        # #1782 F14: unequal series lengths or non-finite fractions must HALT
        # loudly — a bare zip() silently compared the common prefix, and
        # abs(nan - x) > 0 is False, so NaN sailed through the delta check.
        if len(a) != len(f) or not all(math.isfinite(v) for v in (*a, *f)):
            raise HarnessBug(
                f"invariance replicate: malformed arm series in world {world} "
                f"(len A={len(a)}, len F={len(f)}, finite="
                f"{all(math.isfinite(v) for v in (*a, *f))})"
            )
        if any(abs(x - y) > 0 for x, y in zip(a, f, strict=True)):
            raise HarnessBug(f"invariance replicate: arm deltas nonzero in world {world}")
    # SYMMETRIC promotions are NOT a bug (suite run 2 postmortem, 2026-08-09):
    # under shared streams both arms pass or fail IDENTICALLY, and the null
    # generator legitimately passes the gate at its measured ~1% rate — so
    # "zero promotions" fires on nothing-wrong with ~30% probability per
    # replicate (the criterion-fires-when-nothing-is-wrong class, second
    # occurrence). The machinery invariant is ARM SYMMETRY, which the
    # delta check above enforces exactly; symmetric passes are RECORDED on
    # the artifact (`inv_symmetric_passes`, #1782 F14), not print-only.
    if inv_passes > 0 and progress:
        print(
            f"  [{world}] invariance replicate: {inv_passes} SYMMETRIC passes (legit)",
            flush=True,
        )

    artifact_max_counts: list[float] = []
    artifact_deltas: list[float] = []
    artifact_gated_per_rep: list[int] = []
    artifact_machinery_seeds: list[int] = []
    rng = random.Random(base_seed)
    for rep in range(n_replicates):
        wseed = rng.randrange(1 << 30)
        # #1782 RC1 / item 12a: the machinery seed is the NAMED derivation
        # over (base_seed, world, rep) — never the shard-independent rep + 1.
        rep_seed = machinery_seed(base_seed=base_seed, world=world, rep_index=rep)
        artifact_machinery_seeds.append(rep_seed)
        wbatch = make_world(batch, seed=wseed)
        pairs, passes = _replicate(
            wbatch,
            geom,
            cfg,
            rep_seed=rep_seed,
            k_pairs=k_pairs,
            h_blocks=h_blocks,
            shared_stream=False,
        )
        result.n_replicates += 1
        if passes > 0:
            result.replicates_with_gate_pass += 1  # DIAGNOSTIC (item 10) — never gated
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
        # item 10 / A5: the promotion CEILING binds to the decision-level
        # firing (A-favoring IUT); the mirror direction is counted as its own
        # one-sided event so the two bullets are distinct.
        if tv.significant(alpha=cfg.obf_final_alpha):
            result.false_promotions += 1
        if tv.significant_mirror(alpha=cfg.obf_final_alpha):
            result.rule_rejections += 1
        deltas = tv.per_pair_delta
        result.slope_deltas.append(sum(deltas) / len(deltas) if deltas else 0.0)
        if progress and rep % 20 == 19:
            print(
                f"  [{world}] rep {rep + 1}/{n_replicates}: "
                f"decision-promo={result.false_promotions} "
                f"gate-pass-reps={result.replicates_with_gate_pass} "
                f"mirror-rej={result.rule_rejections}",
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
        inv_symmetric_passes=inv_passes,
        replicates_with_gate_pass=result.replicates_with_gate_pass,
        slot_level_passes=result.promotion_count_reported,
        machinery_seeds=artifact_machinery_seeds,
    )
    # prevalence record (#1782 item 11): rate + one-sided 95% lower CP bound
    gated_total = result.artifact.gated_slots
    if gated_total > 0:
        result.artifact.gated_pass_rate = result.promotion_count_reported / gated_total
        result.artifact.gated_pass_rate_lb95 = cp_lower_bound(
            result.promotion_count_reported, gated_total
        )
    return result
