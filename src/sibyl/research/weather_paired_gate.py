"""The paired, event-level weather promotion gate (RSI PR-3b, bar ``weather-venue-bar-v3``).

PURE. No I/O: every input (the rounds' paired records, the family matrix, the family's
trial count K and the R2 verdict) is passed in, so the whole gate is a function of what
the tournament already persisted. ``WeatherTournament.is_auto_promotable`` calls
:func:`assess` after the base strict gates pass, where the ``PAIRED_GATE_ABSENT`` latch
used to be.

THE EVIDENCE. A challenger's round carries ``paired``: per event, the incumbent's and the
challenger's event Brier on exactly the events the challenger scored, and the event's
cell count. The per-event GAIN is ``b_base - b_ch`` (positive = the challenger scored
better), on the same scale as the bar's ``ic_delta``.

THE CONDITIONS (all conjunctive; the design's table, G1-G6; G7, shadow only, is the
promotion path's):

- G1: a scored round with no usable paired record is not evidence, and ends the streak.
- G2: per round, the family-corrected lower bound of the mean gain must exceed ``delta``,
  on at least ``min_events_per_round`` events. The correction is the studentized
  max-statistic over the family on ONE joint event bootstrap per round
  (:func:`round_lower_bound`); Bonferroni over K when the family matrix cannot be used.
- G3: ``streak_required`` consecutive passing rounds, spaced, with disjoint event sets.
- G4: the streak's events, deduplicated, reach ``min_events`` on ``min_dates`` target
  dates; duplicate records that disagree refuse.
- G5: the challenger's event Brier over those events is strictly below the in-sample
  constant (climatology) forecast's.
- G6: the scorecard's ``R2/weather`` verdict is PASS.

Codes returned here are the string values of ``tournament.ReasonCode`` members; the
tournament maps them (and a test pins that every one exists there).
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

import numpy as np

# ---- codes (tournament.ReasonCode values) -----------------------------------------

PAIRED_MISSING = "paired_missing"
ROUND_TOO_SMALL = "round_too_small"
PAIRED_LB_BELOW_DELTA = "paired_lb_below_delta"
FAMILY_COUNT_UNREADABLE = "family_count_unreadable"
STREAK_BELOW_REQUIRED = "streak_below_required"
#: The streak is still accumulating: every counted round passed, and the walk ran out of
#: rounds, or reached an unscored one, before three. No judgement: INSUFFICIENT (F5).
PAIRED_STREAK_INCOMPLETE = "paired_streak_incomplete"
EVIDENCE_FLOOR_UNMET = "evidence_floor_unmet"
EVENT_RECORDS_DISAGREE = "event_records_disagree"
CLIMATOLOGY_FLOOR = "climatology_floor"
R2_NOT_PASS = "r2_not_pass"
R2_UNMEASURED = "r2_unmeasured"
PAIRED_GATE_PASS = "paired_gate_pass"

#: No judgement rendered: archived INSUFFICIENT, never FAIL (the archive serves FAIL
#: rows as "already tried and failed"). The rest of the refusals here are judgements.
INSUFFICIENT_CODES = frozenset(
    {
        PAIRED_MISSING,
        PAIRED_STREAK_INCOMPLETE,
        ROUND_TOO_SMALL,
        FAMILY_COUNT_UNREADABLE,
        EVIDENCE_FLOOR_UNMET,
        EVENT_RECORDS_DISAGREE,
        R2_NOT_PASS,
        R2_UNMEASURED,
    }
)

#: A bootstrap standard error at or below this is ZERO: the θ is excluded from the max
#: and cannot pass. Gains are Brier differences on [0, 1], and the identity θ's are
#: float round-off (about 1e-17), which must not be studentized into noise.
ZERO_SE_TOL = 1e-12


@dataclass(frozen=True)
class PairedGateSpec:
    """The paired gate's thresholds, as ONE committed value. Its digest is written into
    bar v3's ``paired_gate`` text, so the bar's digest covers every field here while
    ``PromotionBar``'s own schema (and so v1's and v2's digests) stays unchanged.
    A changed field is a new spec version, never an edit in place."""

    version: str
    delta: float
    alpha: float
    multiplicity: str
    n_boot: int
    seed_rule: str
    bootstrap_unit: str
    min_events_per_round: int
    min_events: int
    min_dates: int
    date_basis: str
    climatology: str
    r2: str

    def digest(self) -> str:
        """First 16 hex of sha256 over the sorted-key JSON of EVERY field."""
        payload = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()[:16]


PAIRED_GATE_V1 = PairedGateSpec(
    version="paired-gate-v1",
    delta=0.02,
    alpha=0.05,
    multiplicity="maxstat_bootstrap_t_joint",
    n_boot=10_000,
    seed_rule="sha256(family_tag|round_at|event_set_sha256|spec_digest), first 16 hex",
    bootstrap_unit="event",
    min_events_per_round=10,
    min_events=60,
    min_dates=7,
    date_basis="target",
    climatology="in_sample_constant",
    r2="scorecard_R2/weather",
)


# ---- the records ------------------------------------------------------------------


@dataclass(frozen=True)
class PairedEvent:
    """One event of a round's paired record: ``[event_key, b_base, b_ch, n_cells]``."""

    key: str
    b_base: float
    b_ch: float
    n_cells: int

    @property
    def gain(self) -> float:
        return self.b_base - self.b_ch


def _brier_value(x: Any) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    v = float(x)
    return v if math.isfinite(v) and 0.0 <= v <= 1.0 else None


def parse_paired(paired: Any) -> tuple[PairedEvent, ...] | None:
    """The round's paired events IN KEY ORDER, or None when the record is absent or
    malformed.

    KEY ORDER, whatever order the record was persisted in. The bootstrap is positional
    (its seed hashes the sorted keys, its indices land on positions), so a record in row
    order, persisted before the producer sorted (PR #2381) or by a producer that does not,
    would otherwise be judged on another resample than the same events sorted, and fail
    the parity check against a sorted matrix. :func:`parse_matrix` sorts the same way.

    Malformed is fail-closed (no evidence): not a mapping, no ``events`` list, an entry
    that is not ``[str, Brier, Brier, int >= 1]``, a Brier outside [0, 1] or non-finite,
    or an event key repeated within the round (the scorer writes one entry per event).
    """
    if not isinstance(paired, Mapping):
        return None
    raw = paired.get("events")
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    out: list[PairedEvent] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            return None
        key, b_base, b_ch, n_cells = item
        base, ch = _brier_value(b_base), _brier_value(b_ch)
        if (
            not isinstance(key, str)
            or key in seen
            or base is None
            or ch is None
            or isinstance(n_cells, bool)
            or not isinstance(n_cells, int)
            or n_cells < 1
        ):
            return None
        seen.add(key)
        out.append(PairedEvent(key, base, ch, n_cells))
    return tuple(sorted(out, key=lambda e: e.key))


@dataclass(frozen=True)
class FamilyMatrix:
    """One round's family matrix (FOLD 6): every family θ scored on the round's events.

    ``events`` is ``(event_key, b_base, n_cells)`` per event, IN KEY ORDER; ``b_ch`` maps
    each family digest to its per-event Brier in ``events`` order. The gain matrix is
    ``b_base - b_ch``, event x digest. The bootstrap indexes it by position, so the order
    is part of the round: :func:`parse_matrix` sorts it, and a paired record is sorted the
    same way (:func:`parse_paired`).
    """

    events: tuple[tuple[str, float, int], ...]
    b_ch: Mapping[str, tuple[float, ...]]


def parse_matrix(raw: Any) -> FamilyMatrix | None:
    """A persisted family matrix IN KEY ORDER, or None when absent or malformed (then the
    gate falls back to Bonferroni over K: :func:`round_lower_bound`).

    The events are sorted by key and every digest's row is permuted by the SAME
    positions, so each Brier stays with its event whatever order the matrix was
    persisted in (see :class:`FamilyMatrix`)."""
    if not isinstance(raw, Mapping):
        return None
    events, b_ch = raw.get("events"), raw.get("b_ch")
    if not isinstance(events, (list, tuple)) or not events or not isinstance(b_ch, Mapping):
        return None
    evs: list[tuple[str, float, int]] = []
    keys: set[str] = set()
    for e in events:
        if not isinstance(e, (list, tuple)) or len(e) != 3:
            return None
        key, b_base, n_cells = e
        base = _brier_value(b_base)
        if (
            not isinstance(key, str)
            or key in keys
            or base is None
            or isinstance(n_cells, bool)
            or not isinstance(n_cells, int)
            or n_cells < 1
        ):
            return None
        keys.add(key)
        evs.append((key, base, n_cells))
    rows: dict[str, tuple[float, ...]] = {}
    for digest, row in b_ch.items():
        if not isinstance(digest, str) or not isinstance(row, (list, tuple)):
            return None
        vals = tuple(_brier_value(v) for v in row)
        if len(vals) != len(evs) or any(v is None for v in vals):
            return None
        rows[digest] = tuple(float(v) for v in vals if v is not None)
    if not rows:
        return None
    order = sorted(range(len(evs)), key=lambda i: evs[i][0])
    return FamilyMatrix(
        tuple(evs[i] for i in order), {d: tuple(row[i] for i in order) for d, row in rows.items()}
    )


def _dated_matrix(matrix: FamilyMatrix | None) -> FamilyMatrix | None:
    """The matrix restricted to its events with a target date (C2), every row with it;
    None when none is left (the gate then falls back to Bonferroni over K)."""
    if matrix is None:
        return None
    keep = [i for i, e in enumerate(matrix.events) if parse_target_date(e[0]) is not None]
    if len(keep) == len(matrix.events):
        return matrix
    if not keep:
        return None
    return FamilyMatrix(
        tuple(matrix.events[i] for i in keep),
        {d: tuple(row[i] for i in keep) for d, row in matrix.b_ch.items()},
    )


def parse_target_date(event_key: str) -> date | None:
    """``WX:DAILY_HIGH:2026-09-22:NY`` -> 2026-09-22; None for any other shape (the same
    rule as ``weather_fitness._parse_event_key``, which this module may not import:
    it is PURE and that module carries the loader)."""
    parts = event_key.split(":")
    if len(parts) != 4 or parts[0] != "WX" or parts[1] != "DAILY_HIGH":
        return None
    try:
        return date.fromisoformat(parts[2])
    except ValueError:
        return None


# ---- G2: the per-round, family-corrected lower bound ------------------------------


def event_set_sha256(keys: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(sorted(keys)).encode()).hexdigest()


def bootstrap_seed(
    family_tag: str, round_at: str, keys: Sequence[str], spec: PairedGateSpec
) -> int:
    """The round's ONE seed: from the family version, the round, its event set and the
    spec, NEVER from a θ's digest, so every θ of a round is judged on the same resample
    and the critical value cannot depend on which θ is asked about."""
    text = f"{family_tag}|{round_at}|{event_set_sha256(keys)}|{spec.digest()}"
    return int(hashlib.sha256(text.encode()).hexdigest()[:16], 16)


@functools.lru_cache(maxsize=8)
def bootstrap_indices(seed: int, n_events: int, n_boot: int) -> np.ndarray:
    """``n_boot`` x ``n_events`` event indices, resampled with replacement.

    Drawn from ``random.Random(seed).random()``, the one stream Python guarantees to
    reproduce across versions for a given seed, so a re-run reproduces the bound exactly.
    Memoized, because every θ of a round is judged on the same resample; the array is
    read-only so no caller can alter another's.
    """
    rng = random.Random(seed)
    draws = [int(rng.random() * n_events) for _ in range(n_boot * n_events)]
    out = np.asarray(draws, dtype=np.int64).reshape(n_boot, n_events)
    out.flags.writeable = False
    return out


def _quantile(values: np.ndarray, q: float) -> float:
    """The ``q`` quantile: linear between order statistics when every value is finite.
    When ANY value is infinite (a degenerate replicate scored by sign, C1), the UPPER
    bracketing order statistic is taken, even where the bracket itself is finite: linear
    interpolation through an infinite bracket would give NaN, and the upper one is
    conservative for the upper critical value it feeds (a larger ``c``, a lower bound)."""
    if np.isfinite(values).all():
        return float(np.quantile(values, q, method="linear"))
    return float(np.quantile(values, q, method="higher"))


def _studentized(rep_mean: np.ndarray, rep_se: np.ndarray, mean: np.ndarray | float) -> np.ndarray:
    """``(m* - m) / se*`` per replicate entry. An entry whose own se is zero (a resample
    whose draws are all equal) is scored by the SIGN of ``m* - m`` (C1): ``+inf`` above
    the mean, ``-inf`` below, 0 at it. Never dropped: dropping them kept only the
    replicates below the mean when a minority event was missed, and the lower bound
    collapsed onto the mean."""
    diff = rep_mean - mean
    ok = rep_se > ZERO_SE_TOL
    by_sign = np.where(diff > ZERO_SE_TOL, np.inf, np.where(diff < -ZERO_SE_TOL, -np.inf, 0.0))
    return np.where(ok, diff / np.where(ok, rep_se, 1.0), by_sign)


@dataclass(frozen=True)
class RoundBound:
    """G2 on one round for one θ."""

    passed: bool
    code: str | None
    method: str
    n_events: int
    k: int | None
    mean: float | None = None
    lb: float | None = None
    crit: float | None = None
    detail: str = ""
    #: The family matrix's coverage: how many digests it held (None without one).
    n_digests: int | None = None


def _matrix_problem(
    matrix: FamilyMatrix | None,
    events: tuple[PairedEvent, ...],
    digest: str,
    k: int,
    family_digests: frozenset[str] | None,
) -> str | None:
    """Why the family matrix cannot carry this θ's round, or None."""
    if matrix is None:
        return "no family matrix for the round"
    if len(matrix.b_ch) < k:
        return f"the matrix covers {len(matrix.b_ch)} of K={k} digests"
    if family_digests is not None and not family_digests <= set(matrix.b_ch):
        missing = len(family_digests - set(matrix.b_ch))
        return f"the matrix lacks {missing} of the family's {len(family_digests)} digests"
    row = matrix.b_ch.get(digest)
    if row is None:
        return "the matrix has no row for this digest"
    if [e[0] for e in matrix.events] != [e.key for e in events]:
        return "the matrix's events are not this round's"
    for (key, b_base, n_cells), b_ch, ev in zip(matrix.events, row, events, strict=True):
        if (b_base, b_ch, n_cells) != (ev.b_base, ev.b_ch, ev.n_cells):
            return f"the matrix disagrees with the paired record at {key}"
    return None


def round_lower_bound(
    events: tuple[PairedEvent, ...],
    matrix: FamilyMatrix | None,
    *,
    digest: str,
    k: int | None,
    spec: PairedGateSpec,
    family_tag: str,
    round_at: str,
    family_digests: frozenset[str] | None = None,
) -> RoundBound:
    """G2: does this θ's family-corrected lower bound on the round's mean gain exceed
    ``spec.delta``?

    THE MAX-STATISTIC (FOLDS 1 and 3; FOLD 2 corrected 2026-09-26 on measurement): the
    studentized bootstrap-t over the family, :func:`maxstat_bounds`. A zero-se θ (the
    identity, whose gains are 0) is excluded from the max and cannot pass.

    THE FALLBACK. When the matrix is missing, holds fewer than K digests or not every one
    of ``family_digests`` (the registry's, when the caller has them), or does not
    reproduce this θ's paired record on the same events, the bound is Bonferroni over K
    on this θ's own studentized bootstrap-t (:func:`own_bootstrap_t_lb` at ``alpha / K``;
    F4: the percentile tail at alpha / K under-covers at small n). The reason names it.

    THE ORDER CONTRACT. ``events`` and ``matrix.events`` are in KEY ORDER, as
    :func:`parse_paired` and :func:`parse_matrix` return them. The resample is
    positional (the seed hashes the sorted keys; the indices land on positions), so one
    event set in two orders would get two bounds. The parity check compares the two
    event lists element by element, so two orders would also fall back to Bonferroni.
    """
    n = len(events)
    if n < spec.min_events_per_round:
        return RoundBound(
            False, ROUND_TOO_SMALL, "none", n, k,
            detail=f"{n} scored events < {spec.min_events_per_round}",
        )  # fmt: skip
    if k is None or k < 1:
        return RoundBound(
            False, FAMILY_COUNT_UNREADABLE, "none", n, k,
            detail=f"the family's trial count K is unreadable ({k!r})",
        )  # fmt: skip
    idx = bootstrap_indices(
        bootstrap_seed(family_tag, round_at, [e.key for e in events], spec), n, spec.n_boot
    )
    own = np.asarray([e.gain for e in events], dtype=np.float64)
    mean = float(own.mean())
    n_digests = None if matrix is None else len(matrix.b_ch)
    problem = _matrix_problem(matrix, events, digest, k, family_digests)
    if problem is not None:
        lb = own_bootstrap_t_lb(own, idx, spec.alpha / k)
        if lb is None:
            return RoundBound(
                False, PAIRED_LB_BELOW_DELTA, "bonferroni", n, k, mean=mean,
                n_digests=n_digests,
                detail=f"Bonferroni over K={k} ({problem}): zero se, cannot pass",
            )  # fmt: skip
        passed = lb > spec.delta
        return RoundBound(
            passed, None if passed else PAIRED_LB_BELOW_DELTA, "bonferroni", n, k,
            mean=mean, lb=lb, n_digests=n_digests,
            detail=f"Bonferroni over K={k} ({problem}): LB {lb:.4f} vs delta {spec.delta}",
        )  # fmt: skip
    assert matrix is not None  # _matrix_problem returned None
    bounds, crit, n_live = maxstat_bounds(matrix, idx, spec)
    lb_t = bounds[digest]
    if lb_t is None:
        return RoundBound(
            False, PAIRED_LB_BELOW_DELTA, "maxstat", n, k, mean=mean, n_digests=n_digests,
            detail="zero se: excluded from the max, and cannot pass",
        )  # fmt: skip
    passed = lb_t > spec.delta
    return RoundBound(
        passed, None if passed else PAIRED_LB_BELOW_DELTA, "maxstat", n, k,
        mean=mean, lb=lb_t, crit=crit, n_digests=n_digests,
        detail=(
            f"bootstrap-t max-stat over {n_live} of {len(matrix.b_ch)} θ (K={k}): "
            f"c {crit:.3f}, LB {lb_t:.4f} vs delta {spec.delta}"
        ),
    )  # fmt: skip


def own_bootstrap_t_lb(gains: np.ndarray, idx: np.ndarray, tail: float) -> float | None:
    """One θ's studentized bootstrap-t lower bound at tail probability ``tail``: ``m -
    c * se`` with ``c`` the ``1 - tail`` quantile of ``(m*_b - m) / se*_b``, each replicate
    studentized by its own se (a zero-se replicate scored by sign, :func:`_studentized`),
    ``c`` floored at 0 so the bound never exceeds the observed mean, and ``se`` the
    plug-in. None when the plug-in se is zero (the θ cannot pass) or there is no
    replicate (C4). The Bonferroni fallback's statistic (F4), the single-θ form of
    :func:`maxstat_bounds`."""
    n = gains.shape[0]
    se = float(gains.std(ddof=1)) / math.sqrt(n)
    if se <= ZERO_SE_TOL:
        return None
    sample = gains[idx]
    if sample.shape[0] == 0:
        return None
    mean = float(gains.mean())
    tstar = _studentized(sample.mean(axis=1), sample.std(axis=1, ddof=1) / math.sqrt(n), mean)
    return float(mean - max(_quantile(tstar, 1.0 - tail), 0.0) * se)


def maxstat_bounds(
    matrix: FamilyMatrix, idx: np.ndarray, spec: PairedGateSpec
) -> tuple[dict[str, float | None], float, int]:
    """Every θ's family-corrected lower bound on one resample: ``({digest: LB or None},
    c, number of θ in the max)``.

    THE STUDENTIZED BOOTSTRAP-T (FOLD 2 corrected 2026-09-26 on measurement). ``idx`` is
    the round's ONE joint resample (FOLD 1): every θ is recomputed on the same indices.
    For replicate ``b``, ``T*_b = max_k (m*_bk - m_k) / se*_bk``, each θ studentized by
    ITS OWN replicate standard error ``se*_bk = sd(gains_k[idx_b]) / sqrt(n)``; ``c`` is
    ``T*``'s ``1 - alpha`` quantile; ``LB_k = m_k - c * se_k`` with the plug-in
    ``se_k = sd(gains_k) / sqrt(n)``.

    The first implementation studentized every replicate by one bootstrap se per θ. At the
    delta boundary it passed some θ of a correlated 12-θ family in 11.2% of rounds of 10
    events, 7.9% at 20 and 6.7% at 35 (nominal 5%); this statistic gives 3.8%, 3.1% and
    5.4% on the same simulated rounds (DESIGN §3, the measurement tables).

    A θ whose plug-in se is at most :data:`ZERO_SE_TOL` is excluded from the max and has
    no bound (None). A replicate ENTRY whose own se is zero (its draws all equal) is
    scored by the sign of its mean shift and never dropped (C1, :func:`_studentized`);
    ``c`` is floored at 0, so no bound exceeds its θ's observed mean. No replicate at all
    (C4) gives every θ None. (The rates above were measured on continuous gains, where no
    entry is degenerate; the null-family premise test re-measures them after C1.)
    """
    n = idx.shape[1]
    digests = sorted(matrix.b_ch)
    base = np.asarray([e[1] for e in matrix.events], dtype=np.float64)
    gains = base[:, None] - np.asarray([matrix.b_ch[d] for d in digests], dtype=np.float64).T
    means = gains.mean(axis=0)
    se = gains.std(axis=0, ddof=1) / math.sqrt(n)
    live = se > ZERO_SE_TOL
    if not live.any() or idx.shape[0] == 0:
        return {d: None for d in digests}, math.nan, 0
    sample = gains[idx][:, :, live]  # n_boot x n x live θ, every θ on the SAME indices
    z = _studentized(sample.mean(axis=1), sample.std(axis=1, ddof=1) / math.sqrt(n), means[live])
    tstar = z.max(axis=1)
    crit = max(_quantile(tstar, 1.0 - spec.alpha), 0.0)
    bounds: dict[str, float | None] = {
        d: (float(means[i] - crit * se[i]) if live[i] else None) for i, d in enumerate(digests)
    }
    return bounds, crit, int(live.sum())


# ---- G3-G6 ------------------------------------------------------------------------


@dataclass(frozen=True)
class RoundInput:
    """One recorded round of the θ being judged, as the tournament persisted it."""

    round_at: str
    ic: float | None
    paired: Any
    matrix: Any = None


@dataclass(frozen=True)
class StreakRound:
    round_at: str
    events: tuple[PairedEvent, ...]
    bound: RoundBound


@dataclass(frozen=True)
class GateVerdict:
    """:func:`assess`'s answer. ``snapshot`` is what the archived verdict carries (D6)."""

    passed: bool
    code: str
    detail: str
    streak: tuple[StreakRound, ...] = ()
    snapshot: dict[str, Any] = field(default_factory=dict)


def paired_streak(
    rounds: Sequence[RoundInput],
    *,
    digest: str,
    k: int | None,
    spec: PairedGateSpec,
    family_tag: str,
    streak_required: int,
    spaced: Callable[[str, str], bool],
    family_digests: frozenset[str] | None = None,
) -> tuple[tuple[StreakRound, ...], str | None, str, StreakRound | None]:
    """G1-G3. Walk the θ's rounds newest-first and count the passing streak.

    A round that is unscored, has no paired record (G1), is too small or has no K (G2),
    or fails its bound (G2) ENDS the streak: a failed week is never skipped over. A
    passing round too close to the last counted one, or sharing any event with ANY
    counted round (F1), is not fresh evidence: it is skipped, neither counted nor
    breaking (the base streak's spacing rule, extended to the events). Returns the counted
    rounds (newest first), the code that stopped the walk (None if the rounds ran out or
    the streak completed), a detail string, and the NEWEST round as G2 judged it, passed
    or failed (None when G2 never reached it: that round is unscored or has no usable
    paired record). A failed round is never counted, so without the fourth value its
    bound would survive only in the detail string.
    """
    ordered = sorted(rounds, key=lambda r: r.round_at, reverse=True)
    counted: list[StreakRound] = []
    counted_keys: set[str] = set()  # F1: disjoint from EVERY counted round, not the last
    # The newest round as G2 judged it. Only the first iteration (the newest round) can
    # set it: that iteration either returns before G2 or reaches G2 and sets it.
    judged: StreakRound | None = None
    for r in ordered:
        if len(counted) >= streak_required:
            break
        if r.ic is None:
            return (
                tuple(counted), PAIRED_STREAK_INCOMPLETE, f"unscored round at {r.round_at}",
                judged,
            )  # fmt: skip
        events = parse_paired(r.paired)
        if events is None:
            return (
                tuple(counted), PAIRED_MISSING, f"no usable paired record at {r.round_at}",
                judged,
            )  # fmt: skip
        # C2: G2 judges the same events G4 and G5 keep, those with a target date. The
        # producer writes no other today; the gate does not rely on it.
        events = tuple(e for e in events if parse_target_date(e.key) is not None)
        bound = round_lower_bound(
            events, _dated_matrix(parse_matrix(r.matrix)), digest=digest, k=k, spec=spec,
            family_tag=family_tag, round_at=r.round_at, family_digests=family_digests,
        )  # fmt: skip
        if judged is None:
            judged = StreakRound(r.round_at, events, bound)
        if not bound.passed:
            assert bound.code is not None
            return tuple(counted), bound.code, f"{r.round_at}: {bound.detail}", judged
        if counted:
            last = counted[-1]
            if not spaced(last.round_at, r.round_at):
                continue
            if counted_keys & {e.key for e in events}:
                continue
        counted.append(StreakRound(r.round_at, events, bound))
        counted_keys |= {e.key for e in events}
    return tuple(counted), None, "", judged


def evidence_floor(
    streak: Sequence[StreakRound], spec: PairedGateSpec
) -> tuple[tuple[PairedEvent, ...] | None, str | None, str]:
    """G4. The streak's events, deduplicated by key, must reach ``min_events`` on
    ``min_dates`` distinct TARGET dates (``date_basis="target"``).

    The dedup fails closed: two records of one event that disagree in any field refuse
    (``EVENT_RECORDS_DISAGREE``). An event whose key has no parseable target date counts
    toward neither total. Returns the deduplicated, dated events on a pass.
    """
    by_key: dict[str, PairedEvent] = {}
    for sr in streak:
        for ev in sr.events:
            prior = by_key.get(ev.key)
            if prior is not None and prior != ev:
                return None, EVENT_RECORDS_DISAGREE, f"two records of {ev.key} disagree"
            by_key[ev.key] = ev
    dated = {k: parse_target_date(k) for k in by_key}
    kept = tuple(by_key[k] for k in sorted(by_key) if dated[k] is not None)
    n_dates = len({d for d in dated.values() if d is not None})
    detail = (
        f"{len(kept)} events on {n_dates} target dates "
        f"(floor {spec.min_events} on {spec.min_dates})"
    )
    if len(kept) < spec.min_events or n_dates < spec.min_dates:
        return None, EVIDENCE_FLOOR_UNMET, detail
    return kept, None, detail


def climatology_brier(events: Sequence[PairedEvent]) -> float:
    """The in-sample constant forecast's event Brier on these events.

    Each scored event has exactly one YES cell (the loader excludes the rest), so the
    event-weighted YES rate is ``c = mean(1 / n_e)``, and an event's Brier under the
    constant ``c`` is ``((c - 1)^2 + (n_e - 1) c^2) / n_e``: the estimator
    ``score_round_for_weather_venue`` reports as ``base_rate_brier``.
    """
    c = sum(1.0 / e.n_cells for e in events) / len(events)
    return sum(((c - 1.0) ** 2 + (e.n_cells - 1) * c * c) / e.n_cells for e in events) / len(events)


def climatology_floor(events: Sequence[PairedEvent]) -> tuple[str | None, str]:
    """G5. The challenger's event Brier must be STRICTLY below climatology's."""
    b_ch = sum(e.b_ch for e in events) / len(events)
    b_clim = climatology_brier(events)
    detail = f"challenger Brier {b_ch:.4f} vs climatology {b_clim:.4f}"
    return (None if b_ch < b_clim else CLIMATOLOGY_FLOOR), detail


def r2_permits(verdict: str | None) -> tuple[str | None, str]:
    """G6. Only the scorecard's ``PASS`` permits; ``None`` (not measured, or the
    measurement failed) is ``R2_UNMEASURED``; every other status is ``R2_NOT_PASS``."""
    if verdict is None:
        return R2_UNMEASURED, "R2/weather was not measured"
    if verdict == "PASS":
        return None, "R2/weather PASS"
    return R2_NOT_PASS, f"R2/weather {verdict}"


def _finite(v: float | None) -> float | None:
    """A bound as the verdict archive can store it. A round whose replicates are mostly
    degenerate has an infinite critical value and a bound of -inf (C1). Python's
    ``json.dumps`` writes that as ``-Infinity``, which PostgreSQL's ``jsonb`` rejects, and
    the verdict row is then lost. So a non-finite ``lb`` or ``crit`` is recorded as None.
    The round's ``code`` still says it failed its bound, but a None ``lb`` does not say
    which of two causes it was: an infinite bound, or a zero-se θ that has no bound at
    all. The detail string names it; the structured record does not. (``mean`` needs no
    guard: it averages gains that :func:`parse_paired` has already required to be finite
    Briers.)"""
    return v if v is not None and math.isfinite(v) else None


def _round_record(s: StreakRound, k: int | None) -> dict[str, Any]:
    """One judged round in the D6 snapshot: its identity, size, coverage and bound."""
    return {
        "round_at": s.round_at,
        "event_set_sha256": event_set_sha256([e.key for e in s.events])[:16],
        "n_events": s.bound.n_events,
        "method": s.bound.method,
        "coverage": [s.bound.n_digests, k],
        "lb": _finite(s.bound.lb),
        "crit": _finite(s.bound.crit),
    }


def assess(
    rounds: Sequence[RoundInput],
    *,
    digest: str,
    k: int | None,
    r2_verdict: str | None,
    spec: PairedGateSpec,
    family_tag: str,
    streak_required: int,
    spaced: Callable[[str, str], bool],
    family_digests: frozenset[str] | None = None,
) -> GateVerdict:
    """G1-G6 for one θ, in order; the first refusal is the verdict.

    The snapshot (D6) records K, the event-set hash of every streak round, the method
    and bound of each, and the R2 verdict, so an archived verdict can be re-adjudicated.
    ``judged`` is the NEWEST round as G2 judged it, passed or failed, or None when G2
    never reached it. A failed round is never in ``streak``, so without ``judged`` a FAIL
    verdict's own round would have no structured record. ADR-026's v1.1.1 M1 and M2 read
    it.
    """
    streak, stop, why, newest = paired_streak(
        rounds, digest=digest, k=k, spec=spec, family_tag=family_tag,
        streak_required=streak_required, spaced=spaced, family_digests=family_digests,
    )  # fmt: skip
    snapshot: dict[str, Any] = {
        "spec": spec.version,
        "spec_digest": spec.digest(),
        "k": k,
        "r2_verdict": r2_verdict,
        "streak": [_round_record(s, k) for s in streak],
        "judged": None
        if newest is None
        else _round_record(newest, k)
        | {
            "passed": newest.bound.passed,
            "code": newest.bound.code,
            "mean": newest.bound.mean,
        },
    }
    if len(streak) < streak_required:
        # No judgement (INSUFFICIENT), or the newest round itself failed its bound: that
        # code is the verdict. Rounds that ran out while every counted one passed are a
        # streak still accumulating (F5): INSUFFICIENT, never "tried and failed". Only a
        # streak BROKEN by a judged failure is a short streak, FAIL.
        if stop in INSUFFICIENT_CODES or (stop == PAIRED_LB_BELOW_DELTA and not streak):
            assert stop is not None
            return GateVerdict(False, stop, why, streak, snapshot)
        if stop is None:
            return GateVerdict(
                False, PAIRED_STREAK_INCOMPLETE,
                f"paired streak {len(streak)} of {streak_required}: the rounds ran out, "
                "every one passing",
                streak, snapshot,
            )  # fmt: skip
        return GateVerdict(
            False, STREAK_BELOW_REQUIRED,
            f"paired streak {len(streak)} < {streak_required}" + (f" ({why})" if why else ""),
            streak, snapshot,
        )  # fmt: skip
    kept, code, detail = evidence_floor(streak, spec)
    if kept is None:
        assert code is not None
        return GateVerdict(False, code, detail, streak, snapshot)
    code, clim = climatology_floor(kept)
    if code is not None:
        return GateVerdict(False, code, clim, streak, snapshot)
    code, r2 = r2_permits(r2_verdict)
    if code is not None:
        return GateVerdict(False, code, r2, streak, snapshot)
    return GateVerdict(True, PAIRED_GATE_PASS, f"{detail}; {clim}; {r2}", streak, snapshot)
