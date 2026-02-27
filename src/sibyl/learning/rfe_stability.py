"""RFE Stability Selection — bootstrap-based robust feature selection.

Runs sklearn ``RFE`` across multiple bootstrap subsamples, keeping features
that are selected in >threshold% of runs. This is more robust than single-run
Boruta or RFE because it accounts for data variability — features that
consistently survive pruning across different subsamples are truly informative,
not artifacts of a particular train/test split.

Algorithm:
    1. Draw ``n_bootstrap`` subsamples (80% of training data each)
    2. On each subsample, run ``RFE`` with XGBoost estimator
    3. Track how often each feature is selected across runs
    4. Keep features with selection frequency > ``stability_threshold``

Reference: Meinshausen & Bühlmann (2010) "Stability selection".

Dependencies: ``scikit-learn``, ``xgboost`` (both in default sibyl install).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class RFEStabilityResult:
    """Result of RFE stability selection."""

    selected: list[str]  # Features above stability threshold
    stability_scores: dict[str, float]  # Per-feature selection frequency [0, 1]
    n_bootstrap: int
    threshold: float


class RFEStabilitySelector:
    """Bootstrap-aggregated RFE for robust feature selection.

    Usage::

        selector = RFEStabilitySelector(n_bootstrap=30)
        result = selector.run(X_train, y_train, feature_names)
        pruned_features = result.selected
    """

    def __init__(
        self,
        n_bootstrap: int = 30,
        n_features_to_select: float = 0.5,
        step: float = 0.1,
        stability_threshold: float = 0.7,
        random_state: int = 42,
        n_estimators: int = 100,
        max_depth: int = 5,
    ) -> None:
        self._n_bootstrap = n_bootstrap
        self._n_features_to_select = n_features_to_select
        self._step = step
        self._stability_threshold = stability_threshold
        self._random_state = random_state
        self._n_estimators = n_estimators
        self._max_depth = max_depth

    def run(
        self,
        X: np.ndarray,
        y: np.ndarray,
        feature_names: list[str],
        sample_weight: np.ndarray | None = None,
    ) -> RFEStabilityResult:
        """Run bootstrap RFE stability selection.

        Parameters
        ----------
        X : np.ndarray
            Training feature matrix, shape (n_samples, n_features).
        y : np.ndarray
            Binary labels, shape (n_samples,).
        feature_names : list[str]
            Feature column names matching X columns.
        sample_weight : np.ndarray | None
            Optional per-sample weights (subsampled alongside X/y).

        Returns
        -------
        RFEStabilityResult
            Features selected in >threshold fraction of bootstrap runs.
        """
        try:
            from sklearn.feature_selection import RFE
        except ImportError as e:
            raise ImportError(
                "RFEStabilitySelector requires scikit-learn. "
                "Install with: pip install scikit-learn"
            ) from e

        try:
            from xgboost import XGBClassifier
        except ImportError as e:
            raise ImportError(
                "RFEStabilitySelector requires xgboost. "
                "Install with: pip install xgboost"
            ) from e

        rng = np.random.RandomState(self._random_state)
        n_samples = len(X)
        n_features = len(feature_names)
        subsample_size = int(0.8 * n_samples)

        # Count how many times each feature is selected
        selection_counts = np.zeros(n_features, dtype=int)

        for i in range(self._n_bootstrap):
            # Draw bootstrap subsample (without replacement for stability)
            indices = rng.choice(n_samples, size=subsample_size, replace=False)
            X_sub = X[indices]
            y_sub = y[indices]
            w_sub = sample_weight[indices] if sample_weight is not None else None

            # Fit XGBoost + RFE on subsample
            estimator = XGBClassifier(
                n_estimators=self._n_estimators,
                max_depth=self._max_depth,
                learning_rate=0.1,
                random_state=self._random_state + i,
                verbosity=0,
            )

            rfe = RFE(
                estimator=estimator,
                n_features_to_select=self._n_features_to_select,
                step=self._step,
            )

            try:
                rfe.fit(X_sub, y_sub, **self._fit_params(estimator, w_sub))
                selection_counts += rfe.support_.astype(int)
            except Exception:
                logger.debug(
                    "RFE bootstrap %d/%d failed, skipping",
                    i + 1, self._n_bootstrap,
                    exc_info=True,
                )

        # Compute stability scores
        stability_scores = {
            name: float(count / self._n_bootstrap)
            for name, count in zip(feature_names, selection_counts)
        }

        # Select features above threshold
        selected = [
            name for name, score in stability_scores.items()
            if score >= self._stability_threshold
        ]

        logger.info(
            "RFE stability: %d/%d features selected (threshold=%.2f, "
            "n_bootstrap=%d)",
            len(selected), n_features,
            self._stability_threshold, self._n_bootstrap,
        )

        return RFEStabilityResult(
            selected=selected,
            stability_scores=stability_scores,
            n_bootstrap=self._n_bootstrap,
            threshold=self._stability_threshold,
        )

    @staticmethod
    def _fit_params(
        estimator: object,
        sample_weight: np.ndarray | None,
    ) -> dict:
        """Build fit kwargs for the RFE estimator."""
        if sample_weight is not None:
            return {"sample_weight": sample_weight}
        return {}
