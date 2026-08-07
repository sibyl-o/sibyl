"""Power and calibration for the two-arm RSI experiment — run BEFORE block 1.

Why this module exists
----------------------
Amendment A2 left two things open, and they are the same thing wearing two
hats. The pre-registration named its endpoint in prose ("`A`'s acceptance rate
rises and dominates `F`'s") and named its threshold by taste (`δ_min = 0.005
nats/event`). Neither is a decision rule. This module turns both into numbers
before any real observation exists, using only synthetic data — so nothing here
can contaminate the experiment it is sizing.

The unit problem (A2 D6)
------------------------
The original design ran ONE adaptive trajectory against ONE frozen trajectory
and treated its twelve blocks as replicates. They are not: twelve blocks are
repeated measures along two paths, and the treatment — feedback — was assigned
exactly twice. That is pseudoreplication in Hurlbert's sense, and it inflates
significance without bound because the replication is in the *measurement*, not
in the *assignment*.

So the experimental unit here is the **trajectory pair**. `K` pairs are run,
each initialized identically, with feedback randomized within pair. The test
statistic is the paired difference in block-trend slopes, and inference is by
**sign-flip randomization over pairs** — relabel which member of each pair was
the treated one, recompute, count. That permutation is exact, needs no
asymptotics, and its unit is the same unit the treatment was assigned to.

One consequence falls straight out of the combinatorics and is worth stating
before any simulation runs: `K` pairs admit `2^K` relabelings, so the smallest
achievable one-sided p-value is `2^-K`. **K = 4 cannot produce p < 0.05 no
matter how large the effect** (min p = 0.0625). K = 5 is the floor, and it can
only ever *just* clear. This is a structural bound, not a power estimate —
:func:`min_achievable_p` states it, and it is the first thing that should have
been checked about a twelve-block design with two trajectories.

Everything here is pure: no I/O, no DB, no clock, seeds passed explicitly.
"""

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import product

#: Slots assigned per arm per block. Fixed here so power results are
#: reproducible against a stated design rather than an ambient one.
DEFAULT_SLOTS_PER_BLOCK = 20


def _derive_seed(seed: int, pair: int, arm: str) -> int:
    """Per-(experiment, pair, arm) RNG seed that is stable ACROSS PROCESSES.

    The obvious spelling — ``hash((seed, pair, arm))`` — is wrong here, and was
    the first version of this function. Python salts ``str.__hash__`` per
    interpreter (PEP 456 / ``PYTHONHASHSEED``), so a tuple containing a string
    hashes differently in every process. The simulation still looked
    deterministic *within* one run, which is exactly why it slipped through:
    the reproducibility test compared two calls in the same process and passed
    for the wrong reason.

    That is not a cosmetic defect for this module. The pre-registration cites
    its power table as evidence, and evidence a third party cannot recompute is
    not evidence. BLAKE2b is used instead — the same choice, for the same
    reason, as the holdout partition in ``rsi_controls.holdout_arm``.
    """
    digest = hashlib.blake2b(f"rsi-power:{seed}:{pair}:{arm}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big")


def min_achievable_p(k_pairs: int, *, one_sided: bool = True) -> float:
    """Smallest p-value a sign-flip test over ``k_pairs`` can ever return.

    With `K` pairs there are `2^K` equally-likely relabelings under the null,
    so no observed effect — however large — can be rarer than `1/2^K`. A design
    whose floor sits above alpha is incapable of significance and should be
    resized before it is run, not after.
    """
    if k_pairs < 1:
        return 1.0
    floor = 1.0 / (2.0**k_pairs)
    return floor if one_sided else min(1.0, 2.0 * floor)


def smallest_k_for_alpha(alpha: float = 0.05, *, one_sided: bool = True) -> int:
    """Fewest trajectory pairs that make ``alpha`` reachable at all."""
    k = 1
    while min_achievable_p(k, one_sided=one_sided) > alpha and k < 64:
        k += 1
    return k


@dataclass(frozen=True)
class TrajectorySpec:
    """One arm's per-block pass probability as a function of adaptation step.

    ``base`` is the block-0 pass probability; ``slope`` is the per-block rise.
    The frozen arm is exactly this with ``slope = 0.0`` — which is what makes
    the two arms byte-comparable rather than merely similar.
    """

    base: float
    slope: float

    def pass_prob(self, block: int) -> float:
        return min(1.0, max(0.0, self.base + self.slope * block))


def simulate_arm(
    spec: TrajectorySpec,
    *,
    n_blocks: int,
    slots_per_block: int,
    rng: random.Random,
) -> list[float]:
    """Per-block observed pass FRACTION for one arm of one trajectory."""
    out: list[float] = []
    for b in range(n_blocks):
        p = spec.pass_prob(b)
        passes = sum(1 for _ in range(slots_per_block) if rng.random() < p)
        out.append(passes / slots_per_block)
    return out


def _ols_slope(y: Sequence[float]) -> float:
    """Least-squares slope of ``y`` against block index. Zero for n < 2."""
    n = len(y)
    if n < 2:
        return 0.0
    mean_x = (n - 1) / 2.0
    mean_y = sum(y) / n
    num = sum((i - mean_x) * (v - mean_y) for i, v in enumerate(y))
    den = sum((i - mean_x) ** 2 for i in range(n))
    return num / den if den else 0.0


#: O'Brien–Fleming boundaries for TWO looks at two-sided alpha = 0.05 — the
#: design §2 actually declares. Standard OBF constants (z = 1.977·√(K/k)):
#: interim two-sided 0.0052, final two-sided 0.0480. Stated ONE-SIDED here
#: because :func:`sign_flip_p` returns a one-sided p by default.
#:
#: The first version of this module tested one-sided at 0.05 — a bar TWICE as
#: permissive as the protocol's own two-sided 0.05, which inflated every
#: reported power figure (GLM, CRITICAL). These constants exist so the
#: simulation cannot drift from the protocol again.
OBF_INTERIM_ALPHA_ONE_SIDED = 0.0026
OBF_FINAL_ALPHA_ONE_SIDED = 0.0240


@dataclass(frozen=True)
class PairedResult:
    """One realized experiment: K pairs, each an (adaptive, frozen) trajectory.

    Two p-values, because the claim has two conjuncts. ``p_dominance`` tests
    "A's slope exceeds F's"; ``p_a_rises`` tests "A's slope exceeds zero".
    """

    per_pair_delta: list[float]
    per_pair_adaptive_slope: list[float]
    observed: float
    p_dominance: float
    p_a_rises: float
    k_pairs: int
    n_blocks: int

    def significant(self, *, alpha: float = OBF_FINAL_ALPHA_ONE_SIDED) -> bool:
        """Intersection-union: BOTH conjuncts of the claim must clear.

        The claim in §2 is "`A`'s acceptance rate RISES over blocks **and**
        DOMINATES `F`'s". A dominance test alone is satisfied by both arms
        *declining* with `A` declining more slowly (Kimi, MEDIUM) — which is
        not the claim, and in a frozen document the claim and the test must be
        coextensive.

        An intersection-union test needs no multiplicity correction: requiring
        every conjunct to clear at level alpha keeps the conjunction at level
        alpha, because rejecting the union null requires rejecting the hardest
        component.
        """
        return self.p_dominance <= alpha and self.p_a_rises <= alpha


def sign_flip_p(
    deltas: Sequence[float],
    *,
    one_sided: bool = True,
    rng: random.Random | None = None,
) -> float:
    """Exact randomization p over per-pair slope differences.

    Under the null that feedback did nothing, which member of a pair was
    labelled "adaptive" is arbitrary, so every one of the `2^K` sign patterns is
    equally likely. Enumerate them exactly when `K` is small (the regime this
    experiment lives in) and count how many reach the observed mean.

    The p-value is computed with the observed assignment INCLUDED in the null
    reference set, which is why it can never be 0 — the standard correction that
    keeps a permutation test honest at small K.

    ``rng`` is injectable for the sampled branch. It previously hard-coded
    ``random.Random(0)`` *inside* the function, so every call above K=20 drew
    the identical permutation stream and the Monte-Carlo error across
    simulation replicates was perfectly correlated rather than independent
    (Gemini, HIGH). K=12 is the frozen design so this branch is not on the live
    path, but the boundary is reachable and the defect was real.
    """
    k = len(deltas)
    if k == 0:
        return 1.0
    observed = sum(deltas) / k
    if k > 20:  # 2^20 enumerations is the practical ceiling; sample instead
        draws = rng if rng is not None else random.Random(0)
        hits, n_draws = 0, 100_000
        for _ in range(n_draws):
            flipped = sum(d if draws.random() < 0.5 else -d for d in deltas) / k
            if (flipped >= observed) if one_sided else (abs(flipped) >= abs(observed)):
                hits += 1
        return (hits + 1) / (n_draws + 1)
    hits = 0
    for signs in product((1.0, -1.0), repeat=k):
        flipped = sum(s * d for s, d in zip(signs, deltas, strict=True)) / k
        if (flipped >= observed) if one_sided else (abs(flipped) >= abs(observed)):
            hits += 1
    return hits / (2.0**k)


def run_experiment(
    *,
    adaptive: TrajectorySpec,
    frozen: TrajectorySpec,
    k_pairs: int,
    n_blocks: int,
    slots_per_block: int = DEFAULT_SLOTS_PER_BLOCK,
    seed: int = 0,
) -> PairedResult:
    """Simulate one whole experiment and test it the way the protocol will.

    Each pair gets its own seed, so pairs are independent by construction —
    which is the property the trajectory-level claim rests on and the property
    a single-trajectory design cannot have.
    """
    deltas: list[float] = []
    a_slopes: list[float] = []
    for pair in range(k_pairs):
        rng_a = random.Random(_derive_seed(seed, pair, "adaptive"))
        rng_f = random.Random(_derive_seed(seed, pair, "frozen"))
        a = simulate_arm(adaptive, n_blocks=n_blocks, slots_per_block=slots_per_block, rng=rng_a)
        f = simulate_arm(frozen, n_blocks=n_blocks, slots_per_block=slots_per_block, rng=rng_f)
        slope_a = _ols_slope(a)
        a_slopes.append(slope_a)
        deltas.append(slope_a - _ols_slope(f))
    perm_rng = random.Random(_derive_seed(seed, k_pairs, "permutation"))
    return PairedResult(
        per_pair_delta=deltas,
        per_pair_adaptive_slope=a_slopes,
        observed=sum(deltas) / k_pairs if k_pairs else 0.0,
        p_dominance=sign_flip_p(deltas, rng=perm_rng),
        # Second conjunct: does A rise at all? Sign-flipping A's own slopes
        # tests them against zero, which is what "RISES" claims.
        p_a_rises=sign_flip_p(a_slopes, rng=perm_rng),
        k_pairs=k_pairs,
        n_blocks=n_blocks,
    )


def power(
    *,
    true_slope: float,
    base_rate: float,
    k_pairs: int,
    n_blocks: int,
    slots_per_block: int = DEFAULT_SLOTS_PER_BLOCK,
    replicates: int = 400,
    seed: int = 0,
    interim_block: int | None = None,
) -> float:
    """Rejection rate under the protocol's OWN decision rule.

    That rule is: two-sided alpha = 0.05 spent by O'Brien–Fleming over two
    looks, with the intersection-union conjunction at each look. Pass
    ``interim_block`` (6, per §2) to include the interim; omit it for
    final-look-only.

    ``true_slope = 0.0`` gives the empirical FALSE-POSITIVE rate, which is the
    number that decides whether the design is honest before it decides whether
    the design is sensitive.
    """
    adaptive = TrajectorySpec(base=base_rate, slope=true_slope)
    frozen = TrajectorySpec(base=base_rate, slope=0.0)
    hits = 0
    for r in range(replicates):
        rep_seed = seed * 100_003 + r
        if interim_block is not None:
            look = run_experiment(
                adaptive=adaptive,
                frozen=frozen,
                k_pairs=k_pairs,
                n_blocks=interim_block,
                slots_per_block=slots_per_block,
                seed=rep_seed,
            )
            if look.significant(alpha=OBF_INTERIM_ALPHA_ONE_SIDED):
                hits += 1
                continue
        res = run_experiment(
            adaptive=adaptive,
            frozen=frozen,
            k_pairs=k_pairs,
            n_blocks=n_blocks,
            slots_per_block=slots_per_block,
            seed=rep_seed,
        )
        if res.significant(alpha=OBF_FINAL_ALPHA_ONE_SIDED):
            hits += 1
    return hits / replicates


def delta_min_from_nulls(null_infos: Sequence[float], *, floor_nats: float = 0.005) -> float:
    """Pre-registered calibration rule for δ_min (A2 D7).

    ``δ_min = max(floor, P95 of per-event incremental information across the
    null-world replicates)``. The floor is kept because it has an independent
    derivation — 0.005 nats is exactly a consistent 5-percentage-point edge at
    even odds — and the null world may only RAISE the bar, never lower it.

    Directionality matters: a rule that could lower the threshold would let a
    noisy pipeline argue its way to an easier test. This one can only make the
    claim harder, which is the safe direction for a promotion gate.
    """
    if not null_infos:
        return floor_nats
    ordered = sorted(null_infos)
    idx = min(len(ordered) - 1, max(0, int(math.ceil(0.95 * len(ordered))) - 1))
    return max(floor_nats, ordered[idx])
