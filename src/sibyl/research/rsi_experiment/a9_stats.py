"""A9 §7.1 statistics: the composition-tolerance d_max statistic, its
stratified cluster bootstrap, tau derivation, and the verdict predicate.

Pure and I/O-free — every function here takes an already-loaded
:class:`~sibyl.research.rsi_experiment.a7_corpus.A7Corpus` (or the plain
dicts/lists its own reductions emit) and returns a value. The orchestrating
driver (a later task) owns file I/O, the §4.3 seed regime, and family
assembly; this module only computes.

A9 contributes exactly two reductions over the frozen A7 corpus surface
(spec §2.6): ``abs`` (the split-half difference per stream/class) and
``max`` (the worst such difference, ``d_max``) — everything else here is
either the resampling machinery that estimates ``d_max``'s sampling
distribution (the stratified cluster bootstrap, keyed at the trajectory
grain the frozen collector itself resamples at) or a thin wrapper around
the frozen §2.4(b) composition check
(:func:`~sibyl.research.rsi_experiment.a7_sufficiency.check_a7_composition`)
for diagnostics.
"""

from __future__ import annotations

import math
import random

from sibyl.research.rsi_experiment.a7_collector import A7_STREAMS
from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
from sibyl.research.rsi_experiment.a7_corpus import A7_COMPOSITION_CLASSES, A7Corpus, _cls
from sibyl.research.rsi_experiment.a7_sufficiency import check_a7_composition

__all__ = [
    "breaching_keys",
    "composite_fired",
    "cross_stream_class_corr",
    "d_max",
    "d_values",
    "derive_tau",
    "monotone_null_fired",
    "parity_rates",
    "permutation_null_q90",
    "q90",
    "stratified_cluster_bootstrap",
    "verdict",
]

_PARITIES = (0, 1)

#: (stream, parity) — the 6 arms the stratified bootstrap resamples
#: independently, and the key space :func:`parity_rates` fills.
_ARMS: tuple[tuple[str, int], ...] = tuple(
    (stream, parity) for stream in A7_STREAMS for parity in _PARITIES
)

_CLASS_INDEX: dict[str, int] = {cls: i for i, cls in enumerate(A7_COMPOSITION_CLASSES)}
_N_CLASSES = len(A7_COMPOSITION_CLASSES)

#: De-dust precision, PINNED. Every quantity this module quantizes is a
#: DIFFERENCE OF RATES over a corpus arm's slot count, so the coarsest real
#: granularity in play is ``1 / n``; at the registered geometry that is
#: ``1 / 1920 ~= 5.2e-4``. 1e-9 therefore sits FIVE-plus orders of magnitude
#: below the smallest genuine step (it can never merge two distinct rate
#: differences) and SEVEN orders above double-precision representation dust at
#: this scale (~1e-16), so it can only ever remove the dust.
_DEDUST_PLACES = 9


def _dedust(x: float) -> float:
    """Quantize away float representation dust at :data:`_DEDUST_PLACES`.

    ``323/1920 - 131/1920`` is exactly ``0.1`` in rate arithmetic but floats to
    ``0.10000000000000002``. Left alone, that dust survives into
    :func:`derive_tau` — ``math.ceil(0.10000000000000002 * 1000) / 1000`` is
    ``0.101``, a whole millistep above the true value — and then into
    :func:`verdict`, whose §3.2 window compare ``tau_min <= 0.100`` flips a
    correctly-sized instrument to INVALID on two bits of representation error.

    Applied at exactly TWO points (:func:`q90`'s return and each per-cell q90
    inside :func:`derive_tau`), never on the
    :func:`breaching_keys` / seam round-trip path: that path is validated
    against the FROZEN §2.4(b) check's own float comparison and must stay
    bit-faithful to it.
    """
    return round(x, _DEDUST_PLACES)


# ---------------- §2.6 reductions: abs + max ------------------------------


def parity_rates(corpus: A7Corpus) -> dict[tuple[str, int], dict[str, float]]:
    """``(stream, parity) -> class -> rate`` — a thin fan-out over the
    frozen :meth:`A7Corpus.composition_rates`, one call per
    ``A7_STREAMS × (0, 1)`` cell."""
    return {
        (stream, parity): corpus.composition_rates(stream, collection_parity=parity)
        for stream, parity in _ARMS
    }


def d_values(rates: dict[tuple[str, int], dict[str, float]]) -> dict[tuple[str, str], float]:
    """``(stream, class) -> |even - odd|`` — the split-half distance A9
    reduces every class/stream cell to (spec §2.6's ``abs``)."""
    out: dict[tuple[str, str], float] = {}
    for stream in A7_STREAMS:
        even = rates[(stream, 0)]
        odd = rates[(stream, 1)]
        for cls in A7_COMPOSITION_CLASSES:
            out[(stream, cls)] = abs(even[cls] - odd[cls])
    return out


def d_max(rates: dict[tuple[str, int], dict[str, float]]) -> float:
    """The worst split-half distance over every (stream, class) cell —
    spec §2.6's ``max`` reduction."""
    return max(d_values(rates).values())


def breaching_keys(
    rates: dict[tuple[str, int], dict[str, float]], band: float
) -> frozenset[tuple[str, str]]:
    """``(stream, class)`` cells whose split-half distance STRICTLY
    exceeds ``band`` — recomputed from ``rates`` on every call, never
    parsed out of a
    :class:`~sibyl.research.rsi_experiment.a7_sufficiency.CeilingResult`
    ``.detail`` string. Strict ``>`` mirrors the frozen
    :func:`~sibyl.research.rsi_experiment.a7_sufficiency.check_a7_composition`'s
    own boundary — ``d == band`` is NOT a breach."""
    return frozenset(key for key, d in d_values(rates).items() if d > band)


# ---------------- stratified cluster bootstrap ----------------------------


def _trajectories_by_arm(rows: list[dict]) -> dict[tuple[str, int], list[list[dict]]]:
    """Group rows into ``(round, collection_index)`` trajectories (the
    :func:`~sibyl.research.rsi_experiment.a7_replicates.a7_trajectories`
    grouping idiom, WITHOUT its ERROR-voiding — an injected ERROR row is
    data for A9, never a reason to drop the unit), then bucket each
    trajectory into its ``(stream, parity)`` arm. Order within a
    trajectory is NOT preserved or meaningful — the only consumer
    (:func:`_precompute_arm_counts`) is an order-independent per-status
    count tally.

    Order ACROSS trajectories within an arm is meaningful, though, because
    it fixes which pool index each ``rng.randrange`` draw selects. It is
    ``dict`` insertion order over the rows as they arrive — i.e. the frozen
    writer's own row order, which the sha-pinned strict
    :meth:`A7Corpus.load` reproduces byte-for-byte from the snapshot. So
    the bootstrap is reproducible from ``(corpus file, rng seed)`` alone,
    with no sort needed and no dependence on hash randomization."""
    grouped: dict[tuple[str, int, int], list[dict]] = {}
    for row in rows:
        grouped.setdefault((row["stream"], row["round"], row["collection_index"]), []).append(row)
    by_arm: dict[tuple[str, int], list[list[dict]]] = {arm: [] for arm in _ARMS}
    for (stream, _rnd, cidx), traj_rows in grouped.items():
        by_arm[(stream, cidx % 2)].append(traj_rows)
    return by_arm


def _precompute_arm_counts(rows: list[dict]) -> dict[tuple[str, int], list[tuple[int, ...]]]:
    """``arm -> [per-trajectory class-count tuple, ...]`` — computed ONCE
    per corpus so a bootstrap replicate never re-scans a row (B=10,000 ×
    3 cells on an 11,520-row corpus must stay integer-sum cheap: a
    replicate is nothing but summing precomputed tuples)."""
    by_arm = _trajectories_by_arm(rows)
    out: dict[tuple[str, int], list[tuple[int, ...]]] = {}
    for arm, trajs in by_arm.items():
        counts: list[tuple[int, ...]] = []
        for traj_rows in trajs:
            c = [0] * _N_CLASSES
            for r in traj_rows:
                # KeyError on a non-terminal status is deliberate fail-loud:
                # §2.7 corpora arrive through the strict A7Corpus.load, which
                # refuses such rows — the frozen composition_rates would
                # tolerate them silently, and this path must not.
                c[_CLASS_INDEX[_cls(r["status"])]] += 1
            counts.append(tuple(c))
        out[arm] = counts
    return out


def _rates_from_counts(counts: list[tuple[int, ...]]) -> dict[str, float]:
    if not counts:
        return dict.fromkeys(A7_COMPOSITION_CLASSES, 0.0)
    totals = [0] * _N_CLASSES
    for c in counts:
        for i in range(_N_CLASSES):
            totals[i] += c[i]
    n = sum(totals) or 1
    return {A7_COMPOSITION_CLASSES[i]: totals[i] / n for i in range(_N_CLASSES)}


def stratified_cluster_bootstrap(corpus: A7Corpus, *, b: int, rng: random.Random) -> list[float]:
    """``b`` draws of the split-half ``d_max`` statistic under a stratified
    cluster bootstrap: each of the 6 ``(stream, parity)`` arms
    independently resamples its OWN trajectories (the
    ``(round, collection_index)`` grain) with replacement, len-preserving
    — each arm redraws exactly as many trajectories as it holds. Rows
    never move between arms; that is the "stratified" in the name, and
    the zero-variance property an all-identical-trajectories arm exhibits
    under this bootstrap is exactly the test that pins it. Deterministic
    given ``rng`` — the only source of randomness is ``rng.randrange``.
    Refuses (``ValueError``) if any arm holds zero trajectories rather
    than fabricating an all-zero rate for it — a measurement module must
    refuse on a structurally-impossible input, not silently substitute a
    fictional value. Unreachable through a validated
    :class:`A7Corpus` today: ``_validate``'s full-grid requirement
    guarantees every ``(stream, parity)`` arm has at least
    ``k_pairs >= 1`` trajectory."""
    counts_by_arm = _precompute_arm_counts(corpus.rows)
    for arm, pool in counts_by_arm.items():
        if not pool:
            raise ValueError(f"stratified_cluster_bootstrap: empty arm {arm!r}")
    boots: list[float] = []
    for _ in range(b):
        rates: dict[tuple[str, int], dict[str, float]] = {}
        for arm in _ARMS:
            pool = counts_by_arm[arm]
            m = len(pool)
            totals = [0] * _N_CLASSES
            for _draw in range(m):
                drawn = pool[rng.randrange(m)]
                for i in range(_N_CLASSES):
                    totals[i] += drawn[i]
            n = sum(totals) or 1
            rates[arm] = {A7_COMPOSITION_CLASSES[i]: totals[i] / n for i in range(_N_CLASSES)}
        boots.append(d_max(rates))
    return boots


def q90(boots: list[float]) -> float:
    """The pinned q90 convention: sort ascending, index
    ``min(len(boots) - 1, floor(0.90 * len(boots)))``. Not
    ``statistics.quantiles`` or any interpolated convention — this exact
    index, everywhere a q90 is taken. The selected order statistic is
    returned :func:`_dedust`-ed.

    **The floor index sits one rank ABOVE the inverse-ECDF convention**
    (``ceil(0.9 * B) - 1``): at ``B = 10,000`` this reads element 9000
    where inverse-ECDF reads 8999. That is deliberate and is the
    CONSERVATIVE direction under §2.4's false-TERMINAL logic — a q90 that
    is never smaller than the alternative convention's yields a τ that is
    never tighter, so the derived tolerance cannot manufacture a false
    fire. The choice is not free-floating either: §3.3 MEASURES the
    realized false-fire rate at the adopted τ and gates on it
    (``FF_gate ∈ [0.05, 0.15]``), so whichever convention is used is
    absorbed by that measurement rather than assumed correct.
    """
    if not boots:
        raise ValueError("q90: empty boots")
    ordered = sorted(boots)
    idx = min(len(ordered) - 1, math.floor(0.90 * len(ordered)))
    return _dedust(ordered[idx])


# ---------------- tau derivation + verdict --------------------------------


def derive_tau(per_cell_q90: dict[float, float]) -> tuple[float, float, float]:
    """``(tau_min, tau, binding_cell)``. ``tau_min`` is the worst (largest)
    per-cell q90 across the ×(0.5, 1.0, 2.0) nuisance grid; ties on the
    max break toward the LARGER cell (pinned). ``tau`` rounds ``tau_min``
    UP to 3dp (``math.ceil(tau_min * 1000) / 1000``) — it never tightens
    the derived tolerance, only ever widens it onto the 3-decimal grid
    ``composition_band_pp`` lives on.

    Every per-cell q90 is :func:`_dedust`-ed BEFORE the max, the tie
    comparison and the ceil, so ``tau_min``, ``tau``, the selected
    ``binding_cell`` and every downstream :func:`verdict` boundary compare
    all see the same de-dusted values. Without it a q90 of exactly 0.1
    that floats to ``0.10000000000000002`` ceils to ``0.101`` and then
    breaches the §3.2 window at ``tau_min <= 0.100``."""
    if not per_cell_q90:
        raise ValueError("derive_tau: empty per_cell_q90")
    cleaned = {cell: _dedust(v) for cell, v in per_cell_q90.items()}
    tau_min = max(cleaned.values())
    binding_cell = max(cell for cell, v in cleaned.items() if v == tau_min)
    tau = math.ceil(tau_min * 1000) / 1000
    return tau_min, tau, binding_cell


def verdict(*, tau_min: float, tau: float, ff_gate: float, pow_: float) -> str:
    """The §7.1 registered predicate. ``tau`` rides the sealed verdict
    record but is not itself a predicate input — the registered bounds
    are on ``tau_min``, ``ff_gate``, and ``pow_``. Bounds are inclusive as
    written; a band, window, or FF-gate breach is INVALID outright (never
    VACUOUS) regardless of power. ``STRUCTURAL_REFUSAL`` is a driver-level
    exit code, not a value this function ever returns."""
    del tau  # part of the sealed record; not a predicate input itself
    band_ok = 0.030 <= tau_min <= 0.130
    window_ok = tau_min <= 0.100
    ff_ok = 0.05 <= ff_gate <= 0.15
    if band_ok and window_ok and ff_ok:
        return "VALID" if pow_ >= 0.80 else "VALID_BUT_VACUOUS"
    return "INVALID"


# ---------------- diagnostics (Step 5) ------------------------------------


def monotone_null_fired(corpus: A7Corpus) -> bool:
    """``True`` iff the frozen §2.4(b) composition check fires for a
    reason OTHER than split-half. Band forced to 100pp (fraction 1.0)
    makes the split-half prong numerically unreachable — the largest
    possible ``|even - odd|`` is 1.0 and the check is strict ``>`` — so a
    fired result is the strictly-monotone-per-round prong alone."""
    huge_band = {**A7_CONSTANTS, "composition_band_pp": 100.0}
    result = check_a7_composition(corpus, huge_band)
    return not result.ok


def composite_fired(corpus: A7Corpus, *, band_pp: float) -> bool:
    """``True`` iff the frozen §2.4(b) composition check (verbatim — both
    the split-half and monotone prongs live) fires at ``band_pp``.

    ``band_pp`` is in PERCENTAGE POINTS (e.g. ``100 * tau``) — the frozen
    check's own convention — in deliberate contrast to every other
    function in this module (:func:`breaching_keys` and its ``band``
    argument included), which take rate units in ``[0, 1]``. Keyword-only
    so a caller cannot silently pass a rate-unit ``tau`` positionally and
    100x-tighten the check."""
    result = check_a7_composition(corpus, {**A7_CONSTANTS, "composition_band_pp": band_pp})
    return not result.ok


def permutation_null_q90(corpus: A7Corpus, *, n_perm: int, rng: random.Random) -> float:
    """A permutation-null cross-check on ``d_max``: per permutation,
    relabel which trajectories carry the even vs odd parity LABEL within
    each stream — a shuffle-and-resplit that preserves each stream's
    original even/odd trajectory COUNT (a relabeling, not a resample) —
    recompute ``d_max`` under the relabeled parities, and take
    :func:`q90` over the ``n_perm`` draws. Deterministic given ``rng``."""
    if n_perm <= 0:
        raise ValueError("permutation_null_q90: n_perm must be positive")
    counts_by_arm = _precompute_arm_counts(corpus.rows)
    pooled: dict[str, list[tuple[int, ...]]] = {}
    n_even: dict[str, int] = {}
    for stream in A7_STREAMS:
        even = counts_by_arm[(stream, 0)]
        odd = counts_by_arm[(stream, 1)]
        pooled[stream] = list(even) + list(odd)
        n_even[stream] = len(even)
    draws: list[float] = []
    for _ in range(n_perm):
        rates: dict[tuple[str, int], dict[str, float]] = {}
        for stream in A7_STREAMS:
            traj = pooled[stream]
            order = list(range(len(traj)))
            rng.shuffle(order)
            split = n_even[stream]
            rates[(stream, 0)] = _rates_from_counts([traj[i] for i in order[:split]])
            rates[(stream, 1)] = _rates_from_counts([traj[i] for i in order[split:]])
        draws.append(d_max(rates))
    return q90(draws)


def _pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return float("nan")
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    denom = math.sqrt(var_x * var_y)
    if denom == 0.0:
        return float("nan")
    return cov / denom


def cross_stream_class_corr(
    corpora_rates: list[dict[tuple[str, int], dict[str, float]]],
) -> dict[tuple[str, str, str], float]:
    """``(class, stream_a, stream_b) -> Pearson r`` between the two
    streams' per-corpus rate for that class, across the corpora in
    ``corpora_rates`` (each element is one :func:`parity_rates` result; a
    corpus's per-stream rate is the mean of its even/odd halves — the two
    halves are equal-sized in a complete grid, so the mean IS the pooled
    rate). Under shared incumbent worlds all three streams read the
    SAME per-slot randomness, so the expected sign is POSITIVE — a
    strongly negative r flags a broken world-sharing assumption, not
    signal. NaN-safe: fewer than 2 corpora, or zero variance in either
    series, returns ``nan`` rather than raising."""
    series: dict[tuple[str, str], list[float]] = {
        (stream, cls): [] for stream in A7_STREAMS for cls in A7_COMPOSITION_CLASSES
    }
    for rates in corpora_rates:
        for stream in A7_STREAMS:
            for cls in A7_COMPOSITION_CLASSES:
                even = rates[(stream, 0)][cls]
                odd = rates[(stream, 1)][cls]
                series[(stream, cls)].append((even + odd) / 2.0)
    out: dict[tuple[str, str, str], float] = {}
    for i, s1 in enumerate(A7_STREAMS):
        for s2 in A7_STREAMS[i + 1 :]:
            for cls in A7_COMPOSITION_CLASSES:
                out[(cls, s1, s2)] = _pearson(series[(s1, cls)], series[(s2, cls)])
    return out
