"""Combinatorial Purged Cross-Validation (CPCV) — De Prado AFML Ch. 12.

Detects backtest overfitting via Probability of Backtest Overfit (PBO).

CPCV generates C(N, k) combinatorial splits from N groups, choosing k as
test.  Temporal purge + embargo buffers prevent lookahead leakage.

PBO measures what fraction of combinatorial train/test pairings would
select a strategy that actually underperforms out-of-sample — a direct
overfitting diagnostic.

Pure numpy/scipy.  No external ML dependencies.

Usage:
    splitter = CPCVSplitter(
        n_groups=6,
        n_test_groups=2,
        # purge on the LABEL TIME axis, never on row count
        purge_timedelta=np.timedelta64(30, "D"),
    )
    result = splitter.evaluate(timestamps, X, y, model_factory)
    if result.pbo is None:
        raise RuntimeError(result.insufficient_reason)  # NOT a pass
    print(f"PBO = {result.pbo:.3f}")  # < 0.5 is acceptable

Two invariants this module exists to hold:

1. **PBO is never fabricated.** ``pbo`` is ``None`` — not ``0.0`` — when
   fewer than :data:`MIN_PBO_SPLITS` splits were actually scored. ``0.0``
   is the BEST possible score and feeds a hard REJECT gate; returning it
   for an empty run certifies a model on zero evidence. ``pbo == 0.0``
   remains a legitimate value for a genuine run in which no fold showed
   rank inversion.
2. **The purge is measured in TIME, not rows.** Label horizons are stated
   in days; row position is not. On a cross-sectional (ticker-major)
   panel one row is not one day, so ``purge_timedelta`` — a span on the
   timestamp axis — is the only correct knob. The legacy row-counted
   ``purge_window`` is retained for callers whose rows genuinely are the
   time axis (one row per period) and is applied in TIME-SORTED RANK
   order, never in raw array position.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

#: Minimum number of scorable CPCV splits below which PBO is not a
#: statistic at all.
MIN_PBO_SPLITS = 4

#: Nanoseconds in one day — used to read a bare number as a day-span when
#: the timestamps are datetimes.
_NS_PER_DAY = 86_400_000_000_000


def _is_negative_span(value: Any) -> bool:
    """True when a timedelta-like / numeric span is negative."""
    try:
        return bool(value < value * 0)
    except TypeError:
        return False


def _time_order(timestamps: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(order, rank)`` for ``timestamps``.

    ``order[r]`` is the row sitting at temporal rank ``r``; ``rank[i]`` is
    the temporal rank of row ``i``. Stable so equal timestamps keep their
    original relative order (deterministic folds on a cross-sectional
    panel where hundreds of rows share one date).
    """
    order = np.argsort(timestamps, kind="stable")
    rank = np.empty(len(order), dtype=np.intp)
    rank[order] = np.arange(len(order), dtype=np.intp)
    return order, rank


def _coerce_span(span: Any, timestamps: np.ndarray) -> Any:
    """Coerce ``span`` into a value subtractable from ``timestamps``.

    Datetime timestamps accept ``timedelta64`` / ``datetime.timedelta`` /
    ``pandas.Timedelta``, and a bare number is read as DAYS. Numeric
    timestamps take the number as-is (a timedelta is converted to days).
    """
    # NOTE: np.timedelta64 subclasses np.signedinteger, so it must be
    # matched BEFORE the numeric branch or a real timedelta is mistaken
    # for a bare day count.
    is_number = not isinstance(span, np.timedelta64) and isinstance(
        span, (int, float, np.integer, np.floating)
    )
    if np.issubdtype(np.asarray(timestamps).dtype, np.datetime64):
        if is_number:
            return np.timedelta64(int(round(float(span) * _NS_PER_DAY)), "ns")
        return np.timedelta64(span)
    if is_number:
        return float(span)
    return float(np.timedelta64(span) / np.timedelta64(1, "D"))


def _contiguous_rank_segments(sorted_ranks: np.ndarray) -> list[tuple[int, int]]:
    """Split an ascending rank array into ``[(lo, hi), ...]`` runs."""
    if len(sorted_ranks) == 0:
        return []
    breaks = np.flatnonzero(np.diff(sorted_ranks) > 1)
    starts = np.concatenate(([0], breaks + 1))
    ends = np.concatenate((breaks, [len(sorted_ranks) - 1]))
    return [(int(sorted_ranks[s]), int(sorted_ranks[e])) for s, e in zip(starts, ends)]


@dataclass(frozen=True)
class CPCVSplit:
    """A single CPCV train/test partition.

    Attributes:
        train_indices: Array of training sample indices.
        test_indices: Array of test sample indices.
        train_groups: Tuple of group IDs used for training.
        test_groups: Tuple of group IDs used for testing.
    """

    train_indices: np.ndarray
    test_indices: np.ndarray
    train_groups: tuple[int, ...]
    test_groups: tuple[int, ...]


@dataclass
class CPCVResult:
    """Aggregated CPCV evaluation results.

    Attributes:
        pbo: Probability of Backtest Overfit (0-1, lower is better), or
            ``None`` when fewer than :data:`MIN_PBO_SPLITS` splits were
            scorable. ``None`` means NO EVIDENCE and must never be
            treated as a passing value; ``0.0`` means measured-and-clean.
        n_splits: Number of combinatorial splits actually scored (the
            witness for ``pbo`` — persist it alongside).
        is_scores: In-sample scores per split.
        oos_scores: Out-of-sample scores per split.
        rank_logits: Log-odds of OOS rank for the IS-best strategy.
        deflated_sharpe: Deflated Sharpe ratio (if computed).
        insufficient_reason: Human-readable reason ``pbo`` is ``None``.
            ``None`` exactly when ``pbo`` is a real measurement.
    """

    pbo: float | None
    n_splits: int
    is_scores: list[float] = field(default_factory=list)
    oos_scores: list[float] = field(default_factory=list)
    rank_logits: list[float] = field(default_factory=list)
    deflated_sharpe: float | None = None
    insufficient_reason: str | None = None

    @property
    def pbo_measured(self) -> bool:
        """True when ``pbo`` rests on real, scored splits."""
        return self.pbo is not None


class CPCVSplitter:
    """Combinatorial Purged Cross-Validation splitter.

    Args:
        n_groups: Number of temporal groups to partition data into.
        n_test_groups: Number of groups to hold out as test per split.
        purge_window: **Legacy, row-counted.** Number of samples to purge
            either side of a test block, applied in TIME-SORTED RANK order.
            Correct only when one row *is* one time step; on a
            cross-sectional panel (many rows per date) it does not
            correspond to any label horizon — use ``purge_timedelta``.
        embargo_pct: Fraction of the sample count to embargo (in time
            order) after each contiguous test block.
        purge_timedelta: The LABEL HORIZON as a span on the timestamp
            axis — a ``numpy.timedelta64`` / ``datetime.timedelta`` /
            ``pandas.Timedelta`` for datetime timestamps, or a plain
            number in the timestamps' own units (interpreted as DAYS when
            timestamps are datetimes). Any training row whose label
            window can overlap a test block's label window is dropped:
            the exclusion zone is ``[block_start − span, block_end + span]``
            in TIME. This is the De Prado purge and the only knob that is
            correct on a ticker-major panel.
        group_col: Informational name of the grouping column.
    """

    def __init__(
        self,
        n_groups: int = 6,
        n_test_groups: int = 2,
        purge_window: int = 0,
        embargo_pct: float = 0.01,
        group_col: str | None = None,
        purge_timedelta: Any = None,
    ) -> None:
        if n_groups < 3:
            raise ValueError("n_groups must be >= 3")
        if n_test_groups < 1 or n_test_groups >= n_groups:
            raise ValueError("n_test_groups must be in [1, n_groups)")
        if purge_window < 0:
            raise ValueError("purge_window must be >= 0")
        if not 0.0 <= embargo_pct < 1.0:
            raise ValueError("embargo_pct must be in [0, 1)")
        if purge_timedelta is not None and _is_negative_span(purge_timedelta):
            raise ValueError("purge_timedelta must be >= 0")

        self._n_groups = n_groups
        self._n_test_groups = n_test_groups
        self._purge_window = purge_window
        self._embargo_pct = embargo_pct
        self._group_col = group_col
        self._purge_timedelta = purge_timedelta

    @property
    def n_groups(self) -> int:
        return self._n_groups

    @property
    def n_test_groups(self) -> int:
        return self._n_test_groups

    @property
    def group_col(self) -> str | None:
        """Column name used for group-aware splitting (informational)."""
        return self._group_col

    @property
    def n_splits(self) -> int:
        """Total number of combinatorial splits C(n_groups, n_test_groups)."""
        from math import comb

        return comb(self._n_groups, self._n_test_groups)

    def split(
        self,
        timestamps: np.ndarray,
        labels: np.ndarray | None = None,
        groups: np.ndarray | None = None,
    ) -> list[CPCVSplit]:
        """Generate all combinatorial purged splits.

        Args:
            timestamps: 1D array of sample timestamps (used for ordering).
                Must be sortable (numeric or datetime).
            labels: Ignored (accepted for API compatibility with sklearn).
            groups: Optional 1D array of group labels (e.g., game_id).
                When provided, all samples sharing a group value are kept
                together in the same fold.  Groups are ordered by their
                earliest timestamp.

        Returns:
            List of CPCVSplit objects.
        """
        if groups is not None:
            return self._split_grouped(timestamps, groups)

        n_samples = len(timestamps)
        if n_samples < self._n_groups:
            raise ValueError(f"Need at least {self._n_groups} samples, got {n_samples}")

        # Time order: `order[r]` = row at temporal rank r, `rank[i]` = rank of row i.
        order, rank = _time_order(timestamps)

        # Assign samples to groups (roughly equal-sized temporal blocks)
        group_boundaries = np.array_split(order, self._n_groups)
        group_indices: list[np.ndarray] = [np.sort(g) for g in group_boundaries]

        embargo_size = max(1, int(n_samples * self._embargo_pct))

        splits: list[CPCVSplit] = []
        n_dropped = 0
        for test_groups in combinations(range(self._n_groups), self._n_test_groups):
            train_groups = tuple(g for g in range(self._n_groups) if g not in test_groups)

            test_idx = np.concatenate([group_indices[g] for g in test_groups])
            train_idx = np.concatenate([group_indices[g] for g in train_groups])

            # Purge (label-overlap in TIME) + embargo (time-ordered tail).
            if self._purge_window > 0 or self._embargo_pct > 0 or self._purge_timedelta is not None:
                excluded = self._exclusion_mask(timestamps, order, rank, test_idx, embargo_size)
                train_idx = np.asarray(train_idx[~excluded[train_idx]])

            if len(train_idx) == 0 or len(test_idx) == 0:
                n_dropped += 1
                continue

            splits.append(
                CPCVSplit(
                    train_indices=np.sort(train_idx),
                    test_indices=np.sort(test_idx),
                    train_groups=train_groups,
                    test_groups=test_groups,
                )
            )

        self._log_split_outcome(len(splits), n_dropped, extra="")
        return splits

    def _split_grouped(
        self,
        timestamps: np.ndarray,
        groups: np.ndarray,
    ) -> list[CPCVSplit]:
        """Generate combinatorial purged splits with group-aware fold assignment.

        All samples sharing a group value (e.g., same game_id or event_slug)
        are kept together in the same fold.  Groups are ordered by their
        earliest timestamp, then assigned to CPCV blocks.

        Purge/embargo is group-aware: if *any* sample from a training group
        falls within the exclusion zone, the *entire* group is removed from
        training.  This prevents partial-event leakage.
        """
        n_samples = len(timestamps)
        if len(groups) != n_samples:
            raise ValueError(
                f"groups length ({len(groups)}) must match timestamps length ({n_samples})"
            )

        # Discover unique groups, their sample indices, and earliest timestamp
        group_indices_map: dict[Any, list[int]] = {}
        group_first_ts: dict[Any, Any] = {}

        for i in range(n_samples):
            key = groups[i]
            # Use native Python type for hashable dict keys
            if hasattr(key, "item"):
                key = key.item()
            if key not in group_indices_map:
                group_indices_map[key] = []
                group_first_ts[key] = timestamps[i]
            group_indices_map[key].append(i)
            if timestamps[i] < group_first_ts[key]:
                group_first_ts[key] = timestamps[i]

        order, rank = _time_order(timestamps)

        sorted_group_keys = sorted(group_indices_map.keys(), key=lambda g: group_first_ts[g])
        n_unique = len(sorted_group_keys)
        if n_unique < self._n_groups:
            raise ValueError(f"Need at least {self._n_groups} unique groups, got {n_unique}")

        # Assign groups to CPCV blocks (roughly equal-count temporal blocks)
        group_blocks: list[list[Any]] = [
            list(chunk) for chunk in np.array_split(sorted_group_keys, self._n_groups)
        ]

        # Build per-block index arrays
        block_indices: list[np.ndarray] = []
        for block in group_blocks:
            idx_list: list[int] = []
            for g in block:
                idx_list.extend(group_indices_map[g])
            block_indices.append(np.sort(np.array(idx_list, dtype=np.intp)))

        embargo_size = max(1, int(n_samples * self._embargo_pct))

        splits: list[CPCVSplit] = []
        n_dropped = 0
        for test_block_ids in combinations(range(self._n_groups), self._n_test_groups):
            train_block_ids = tuple(b for b in range(self._n_groups) if b not in test_block_ids)

            test_idx = np.concatenate([block_indices[b] for b in test_block_ids])
            train_idx = np.concatenate([block_indices[b] for b in train_block_ids])

            # Group-aware purge & embargo
            if self._purge_window > 0 or self._embargo_pct > 0 or self._purge_timedelta is not None:
                train_idx = self._apply_group_purge_embargo(
                    timestamps, order, rank, train_idx, test_idx, embargo_size, groups
                )

            if len(train_idx) == 0 or len(test_idx) == 0:
                n_dropped += 1
                continue

            splits.append(
                CPCVSplit(
                    train_indices=np.sort(train_idx),
                    test_indices=np.sort(test_idx),
                    train_groups=train_block_ids,
                    test_groups=test_block_ids,
                )
            )

        self._log_split_outcome(len(splits), n_dropped, extra=f", {n_unique} unique groups")
        return splits

    def evaluate(
        self,
        timestamps: np.ndarray,
        X: np.ndarray,
        y: np.ndarray,
        model_factory: Callable[[], Any],
        scorer: Callable[[Any, np.ndarray, np.ndarray], float] | None = None,
        groups: np.ndarray | None = None,
    ) -> CPCVResult:
        """Run CPCV evaluation and compute PBO.

        Args:
            timestamps: 1D array of sample timestamps.
            X: 2D feature matrix (n_samples, n_features).
            y: 1D label array.
            model_factory: Callable returning a fresh model with fit/predict.
            scorer: Callable(model, X, y) → float score (higher is better).
                Default uses accuracy.
            groups: Optional 1D array of group labels for group-aware splitting.

        Returns:
            CPCVResult with PBO and per-split scores.
        """
        if scorer is None:
            scorer = self._default_scorer

        splits = self.split(timestamps, groups=groups)

        is_scores: list[float] = []
        oos_scores: list[float] = []

        for split in splits:
            model = model_factory()
            X_train = X[split.train_indices]
            y_train = y[split.train_indices]
            X_test = X[split.test_indices]
            y_test = y[split.test_indices]

            model.fit(X_train, y_train)

            is_score = scorer(model, X_train, y_train)
            oos_score = scorer(model, X_test, y_test)

            is_scores.append(is_score)
            oos_scores.append(oos_score)

        pbo = self.probability_of_backtest_overfit(is_scores, oos_scores)

        insufficient_reason: str | None = None
        if pbo is None:
            insufficient_reason = (
                f"insufficient_scorable_splits: {len(is_scores)} scored, {MIN_PBO_SPLITS} required"
            )
            logger.error(
                "CPCV: PBO NOT COMPUTED — %s. This is NOT a passing result; "
                "callers must fail closed.",
                insufficient_reason,
            )

        return CPCVResult(
            pbo=pbo,
            n_splits=len(splits),
            is_scores=is_scores,
            oos_scores=oos_scores,
            insufficient_reason=insufficient_reason,
        )

    @staticmethod
    def probability_of_backtest_overfit(
        is_scores: list[float],
        oos_scores: list[float],
        *,
        min_splits: int = MIN_PBO_SPLITS,
    ) -> float | None:
        """Compute PBO as the IS/OOS pairwise rank-inversion frequency.

        PBO = the fraction of split pairs whose in-sample ordering is
        reversed out-of-sample.  Lower PBO = less likely to be overfit.

        Args:
            is_scores: In-sample scores per split/strategy.
            oos_scores: Out-of-sample scores per split/strategy (same length).
            min_splits: Fewest splits from which a PBO may be reported.

        Returns:
            PBO in [0, 1], or **None when fewer than ``min_splits`` splits
            were scored**. ``None`` is "no evidence" and must never be
            treated as a pass — the empty case previously returned ``0.0``,
            the single most favourable value, which certified a model on
            zero folds. A genuine run in which no fold inverted still
            returns ``0.0``.

        Raises:
            ValueError: if the two score lists differ in length.
        """
        if len(is_scores) != len(oos_scores):
            raise ValueError(
                "is_scores and oos_scores must be the same length, got "
                f"{len(is_scores)} and {len(oos_scores)}"
            )

        n = len(is_scores)
        if n < min_splits:
            return None

        is_arr = np.array(is_scores)
        oos_arr = np.array(oos_scores)

        # Pairwise IS/OOS rank inversions.
        n_comparisons = 0
        n_overfit = 0
        for i in range(n):
            for j in range(i + 1, n):
                n_comparisons += 1
                # If i is better IS but worse OOS, or vice versa
                is_i_better = is_arr[i] > is_arr[j]
                oos_i_better = oos_arr[i] > oos_arr[j]

                if is_i_better != oos_i_better:
                    n_overfit += 1

        if n_comparisons == 0:
            return None

        return n_overfit / n_comparisons

    @staticmethod
    def deflated_sharpe_ratio(
        sharpe: float,
        n_trials: int,
        variance: float,
        skewness: float = 0.0,
        kurtosis: float = 3.0,
    ) -> float:
        """Deflated Sharpe Ratio (DSR) — De Prado (2014).

        Adjusts the Sharpe ratio for the number of trials (strategies tested),
        accounting for non-normal return distributions.

        DSR = P(SR_true > 0 | SR_observed, N_trials)

        Args:
            sharpe: Observed Sharpe ratio.
            n_trials: Number of strategies/backtests tried.
            variance: Variance of the Sharpe ratio estimator.
            skewness: Skewness of returns (0 = normal).
            kurtosis: Kurtosis of returns (3 = normal).

        Returns:
            DSR probability in [0, 1]. High values (>0.95) = likely genuine.
        """
        from scipy import stats

        if n_trials < 1 or variance <= 0:
            return 0.0

        # Expected maximum Sharpe under null (Euler-Mascheroni correction)
        euler_mascheroni = 0.5772156649
        expected_max_sr = (1 - euler_mascheroni) * stats.norm.ppf(
            1 - 1 / n_trials
        ) + euler_mascheroni * stats.norm.ppf(1 - 1 / (n_trials * np.e))

        # Sharpe ratio standard error with higher-moment correction
        se = np.sqrt(variance) * np.sqrt(1 - skewness * sharpe + ((kurtosis - 1) / 4) * sharpe**2)

        if se <= 0:
            return 1.0 if sharpe > expected_max_sr else 0.0

        # Probability that true SR exceeds 0 given observed SR
        dsr = float(stats.norm.cdf((sharpe - expected_max_sr) / se))
        return dsr

    # -- Internal ---------------------------------------------------------

    def _log_split_outcome(self, n_kept: int, n_dropped: int, *, extra: str) -> None:
        """One line per ``split()`` — LOUD when folds were emptied.

        A dropped fold is not cosmetic: enough of them and PBO rests on
        nothing, so this is an ERROR (the audit's "silent-empty" class),
        not the INFO it used to be.
        """
        summary = (
            f"CPCV: {n_kept} splits from C({self._n_groups}, {self._n_test_groups})"
            f"{extra}, purge_window={self._purge_window}, "
            f"purge_timedelta={self._purge_timedelta}, "
            f"embargo={self._embargo_pct * 100:.2f}%"
        )
        if n_dropped:
            logger.error(
                "%s — %d fold(s) DROPPED (train or test emptied by purge/embargo); "
                "PBO computed from %d fold(s)",
                summary,
                n_dropped,
                n_kept,
            )
        else:
            logger.info("%s", summary)

    def _exclusion_mask(
        self,
        timestamps: np.ndarray,
        order: np.ndarray,
        rank: np.ndarray,
        test_idx: np.ndarray,
        embargo_size: int,
    ) -> np.ndarray:
        """Boolean per-row mask of what a test block excludes from training.

        All arithmetic is in TIME — either the temporal rank order (legacy
        ``purge_window`` rows, ``embargo_pct`` tail) or the timestamp axis
        itself (``purge_timedelta``). Raw array position is never used:
        on a ticker-major panel row ``i + 1`` is the same ticker at a later
        date, so index arithmetic there purges an arbitrary ticker over an
        arbitrary span.
        """
        n = len(timestamps)
        excluded_by_rank = np.zeros(n, dtype=bool)

        test_ranks = np.sort(rank[test_idx])
        segments = _contiguous_rank_segments(test_ranks)

        for lo, hi in segments:
            # Purge: `purge_window` rows either side, in time order.
            if self._purge_window > 0:
                a = max(0, lo - self._purge_window)
                b = min(n - 1, hi + self._purge_window)
                excluded_by_rank[a : b + 1] = True
            # Embargo: the next `embargo_size` rows in time order.
            if embargo_size > 0:
                b = min(n - 1, hi + embargo_size)
                excluded_by_rank[hi + 1 : b + 1] = True

        excluded = np.zeros(n, dtype=bool)
        excluded[order] = excluded_by_rank

        # De Prado purge on the LABEL TIME axis: drop every training row
        # whose label window [t, t + span] can overlap the block's.
        if self._purge_timedelta is not None:
            span = _coerce_span(self._purge_timedelta, timestamps)
            ts = np.asarray(timestamps)
            for lo, hi in segments:
                t_lo = ts[order[lo]]
                t_hi = ts[order[hi]]
                excluded |= (ts >= (t_lo - span)) & (ts <= (t_hi + span))

        return excluded

    def _apply_group_purge_embargo(
        self,
        timestamps: np.ndarray,
        order: np.ndarray,
        rank: np.ndarray,
        train_idx: np.ndarray,
        test_idx: np.ndarray,
        embargo_size: int,
        groups: np.ndarray,
    ) -> np.ndarray:
        """:meth:`_exclusion_mask` with whole-group removal.

        If *any* sample in a training group falls within the purge or embargo
        zone, the *entire* group is excluded from training.  This prevents
        partial-event leakage (e.g., some lines from a game leaking into
        training while others are in test).
        """
        excluded = self._exclusion_mask(timestamps, order, rank, test_idx, embargo_size)

        def _key(idx: int) -> Any:
            k = groups[idx]
            return k.item() if hasattr(k, "item") else k

        groups_to_exclude: set[Any] = {_key(int(idx)) for idx in train_idx if excluded[int(idx)]}
        if not groups_to_exclude:
            return np.asarray(train_idx)

        mask = np.array([_key(int(idx)) not in groups_to_exclude for idx in train_idx])
        return np.asarray(train_idx[mask])

    @staticmethod
    def _default_scorer(
        model: Any,
        X: np.ndarray,
        y: np.ndarray,
    ) -> float:
        """Default scorer: accuracy."""
        preds = model.predict(X)
        return float(np.mean(preds == y))


# ------------------------------------------------------------------ #
#  Standalone utilities                                                #
# ------------------------------------------------------------------ #


def deflated_sharpe_ratio(
    sharpe: float,
    n_trials: int,
    variance: float,
    skewness: float = 0.0,
    kurtosis: float = 3.0,
) -> float:
    """Deflated Sharpe Ratio — module-level convenience wrapper.

    See ``CPCVSplitter.deflated_sharpe_ratio`` for full documentation.
    Importable as ``from sibyl.domains.shared.cpcv import deflated_sharpe_ratio``.
    """
    return CPCVSplitter.deflated_sharpe_ratio(
        sharpe,
        n_trials,
        variance,
        skewness,
        kurtosis,
    )
