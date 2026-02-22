"""Combinatorial Purged Cross-Validation (CPCV) — De Prado AFML Ch. 12.

Detects backtest overfitting via Probability of Backtest Overfit (PBO).

CPCV generates C(N, k) combinatorial splits from N groups, choosing k as
test.  Temporal purge + embargo buffers prevent lookahead leakage.

PBO measures what fraction of combinatorial train/test pairings would
select a strategy that actually underperforms out-of-sample — a direct
overfitting diagnostic.

Pure numpy/scipy.  No external ML dependencies.

Usage:
    splitter = CPCVSplitter(n_groups=6, n_test_groups=2)
    result = splitter.evaluate(timestamps, X, y, model_factory)
    print(f"PBO = {result.pbo:.3f}")  # < 0.5 is acceptable
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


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
        pbo: Probability of Backtest Overfit (0-1, lower is better).
        n_splits: Number of combinatorial splits evaluated.
        is_scores: In-sample scores per split.
        oos_scores: Out-of-sample scores per split.
        rank_logits: Log-odds of OOS rank for the IS-best strategy.
        deflated_sharpe: Deflated Sharpe ratio (if computed).
    """

    pbo: float
    n_splits: int
    is_scores: list[float] = field(default_factory=list)
    oos_scores: list[float] = field(default_factory=list)
    rank_logits: list[float] = field(default_factory=list)
    deflated_sharpe: float | None = None


class CPCVSplitter:
    """Combinatorial Purged Cross-Validation splitter.

    Args:
        n_groups: Number of temporal groups to partition data into.
        n_test_groups: Number of groups to hold out as test per split.
        purge_window: Number of samples to purge at train/test boundary.
        embargo_pct: Fraction of training set to embargo after each test group.
    """

    def __init__(
        self,
        n_groups: int = 6,
        n_test_groups: int = 2,
        purge_window: int = 0,
        embargo_pct: float = 0.01,
    ) -> None:
        if n_groups < 3:
            raise ValueError("n_groups must be >= 3")
        if n_test_groups < 1 or n_test_groups >= n_groups:
            raise ValueError("n_test_groups must be in [1, n_groups)")
        if purge_window < 0:
            raise ValueError("purge_window must be >= 0")
        if not 0.0 <= embargo_pct < 1.0:
            raise ValueError("embargo_pct must be in [0, 1)")

        self._n_groups = n_groups
        self._n_test_groups = n_test_groups
        self._purge_window = purge_window
        self._embargo_pct = embargo_pct

    @property
    def n_groups(self) -> int:
        return self._n_groups

    @property
    def n_test_groups(self) -> int:
        return self._n_test_groups

    @property
    def n_splits(self) -> int:
        """Total number of combinatorial splits C(n_groups, n_test_groups)."""
        from math import comb

        return comb(self._n_groups, self._n_test_groups)

    def split(
        self,
        timestamps: np.ndarray,
        labels: np.ndarray | None = None,
    ) -> list[CPCVSplit]:
        """Generate all combinatorial purged splits.

        Args:
            timestamps: 1D array of sample timestamps (used for ordering).
                Must be sortable (numeric or datetime).
            labels: Ignored (accepted for API compatibility with sklearn).

        Returns:
            List of CPCVSplit objects.
        """
        n_samples = len(timestamps)
        if n_samples < self._n_groups:
            raise ValueError(
                f"Need at least {self._n_groups} samples, got {n_samples}"
            )

        # Sort indices by timestamp
        sorted_idx = np.argsort(timestamps)

        # Assign samples to groups (roughly equal-sized temporal blocks)
        group_boundaries = np.array_split(sorted_idx, self._n_groups)
        group_indices: list[np.ndarray] = [
            np.sort(g) for g in group_boundaries
        ]

        embargo_size = max(1, int(n_samples * self._embargo_pct))

        splits: list[CPCVSplit] = []
        for test_groups in combinations(range(self._n_groups), self._n_test_groups):
            train_groups = tuple(
                g for g in range(self._n_groups) if g not in test_groups
            )

            test_idx = np.concatenate([group_indices[g] for g in test_groups])
            train_idx = np.concatenate([group_indices[g] for g in train_groups])

            # Apply purge: remove training samples within purge_window of
            # any test sample boundary
            if self._purge_window > 0 or self._embargo_pct > 0:
                train_idx = self._apply_purge_embargo(
                    train_idx, test_idx, embargo_size,
                )

            if len(train_idx) == 0 or len(test_idx) == 0:
                continue

            splits.append(CPCVSplit(
                train_indices=np.sort(train_idx),
                test_indices=np.sort(test_idx),
                train_groups=train_groups,
                test_groups=test_groups,
            ))

        logger.info(
            "CPCV: %d splits from C(%d, %d), purge=%d, embargo=%.2f%%",
            len(splits), self._n_groups, self._n_test_groups,
            self._purge_window, self._embargo_pct * 100,
        )
        return splits

    def evaluate(
        self,
        timestamps: np.ndarray,
        X: np.ndarray,
        y: np.ndarray,
        model_factory: Callable[[], Any],
        scorer: Callable[[Any, np.ndarray, np.ndarray], float] | None = None,
    ) -> CPCVResult:
        """Run CPCV evaluation and compute PBO.

        Args:
            timestamps: 1D array of sample timestamps.
            X: 2D feature matrix (n_samples, n_features).
            y: 1D label array.
            model_factory: Callable returning a fresh model with fit/predict.
            scorer: Callable(model, X, y) → float score (higher is better).
                Default uses accuracy.

        Returns:
            CPCVResult with PBO and per-split scores.
        """
        if scorer is None:
            scorer = self._default_scorer

        splits = self.split(timestamps)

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

        return CPCVResult(
            pbo=pbo,
            n_splits=len(splits),
            is_scores=is_scores,
            oos_scores=oos_scores,
        )

    @staticmethod
    def probability_of_backtest_overfit(
        is_scores: list[float],
        oos_scores: list[float],
    ) -> float:
        """Compute PBO using the rank-frequency approach.

        PBO = fraction of combinations where the IS-best strategy ranks
        below median OOS.  Lower PBO = less likely to be overfit.

        Args:
            is_scores: In-sample scores per split/strategy.
            oos_scores: Out-of-sample scores per split/strategy.

        Returns:
            PBO in [0, 1].
        """
        if len(is_scores) < 2 or len(oos_scores) < 2:
            return 0.0

        n = len(is_scores)
        is_arr = np.array(is_scores)
        oos_arr = np.array(oos_scores)

        # For each IS-best, check its OOS rank
        # Rank: 1 = best (highest score), n = worst
        overfit_count = 0
        for i in range(n):
            # IS rank of split i among all splits
            is_rank = np.sum(is_arr >= is_arr[i])  # 1-based, ties go high

            # If this is the IS-best (rank 1), check OOS rank
            if is_rank == 1:
                oos_rank = np.sum(oos_arr >= oos_arr[i])
                # Overfit if OOS rank is below median (rank > n/2)
                if oos_rank > n / 2:
                    overfit_count += 1

        # Use pairwise comparison for more robust PBO estimate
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
            return 0.0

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
        expected_max_sr = (
            (1 - euler_mascheroni) * stats.norm.ppf(1 - 1 / n_trials)
            + euler_mascheroni * stats.norm.ppf(1 - 1 / (n_trials * np.e))
        )

        # Sharpe ratio standard error with higher-moment correction
        se = np.sqrt(variance) * np.sqrt(
            1
            - skewness * sharpe
            + ((kurtosis - 1) / 4) * sharpe**2
        )

        if se <= 0:
            return 1.0 if sharpe > expected_max_sr else 0.0

        # Probability that true SR exceeds 0 given observed SR
        dsr = float(stats.norm.cdf((sharpe - expected_max_sr) / se))
        return dsr

    # -- Internal ---------------------------------------------------------

    def _apply_purge_embargo(
        self,
        train_idx: np.ndarray,
        test_idx: np.ndarray,
        embargo_size: int,
    ) -> np.ndarray:
        """Remove training samples near test boundaries.

        Two exclusion zones:
        1. Purge: ±purge_window samples around each test boundary
        2. Embargo: embargo_size samples immediately after each test group end
        """
        test_set = set(test_idx)
        test_max = int(test_idx.max())

        exclude = set()

        # Purge window: remove training samples within purge_window of test
        if self._purge_window > 0:
            for t in test_idx:
                for offset in range(-self._purge_window, self._purge_window + 1):
                    idx = int(t) + offset
                    if idx not in test_set:
                        exclude.add(idx)

        # Embargo: remove training samples immediately after test period
        if embargo_size > 0:
            for i in range(1, embargo_size + 1):
                exclude.add(test_max + i)

        # Also embargo after any interior test group boundaries
        # (for non-contiguous test groups)
        if self._embargo_pct > 0:
            test_sorted = np.sort(test_idx)
            gaps = np.diff(test_sorted)
            for gi, gap in enumerate(gaps):
                if gap > 1:
                    # End of an interior test segment
                    boundary = int(test_sorted[gi])
                    for i in range(1, embargo_size + 1):
                        exclude.add(boundary + i)

        mask = np.array([int(idx) not in exclude for idx in train_idx])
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
