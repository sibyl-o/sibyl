"""Target-aware feature selection via permutation importance.

Complements :class:`BorutaSHAPSelector` and :class:`ConsensusFeatureSelector`
with a direct, model-agnostic approach: shuffle each feature on the
validation set and measure the degradation in a target-aware metric
(Brier score or AUC).  Features whose permutation causes no degradation
(or improvement) are noise and can be pruned.

The key advantage over importance-threshold pruning is that this method
is **target-aware** — it measures feature value in terms of the actual
scoring metric, not an internal proxy like split gain or SHAP magnitude.

Usage::

    selector = PermutationImportanceSelector(metric="brier", n_repeats=5)
    selected = selector.select(model, X_val, y_val)
    print(f"Selected {len(selected)}/{X_val.shape[1]} features")

References:
    Breiman, L. (2001). "Random Forests." Machine Learning 45(1).
    (Permutation importance as variable importance measure)
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


class PermutationImportanceSelector:
    """Target-aware feature selection via permutation importance on validation set.

    Parameters
    ----------
    metric:
        Scoring metric: ``"brier"`` (lower is better → degradation = increase)
        or ``"auc"`` (higher is better → degradation = decrease).
    n_repeats:
        Number of permutation repeats per feature (averaged).
    threshold:
        Minimum importance (degradation) to keep a feature.  Features with
        importance <= threshold are pruned.  Use 0.0 to keep all features
        that have any positive contribution.
    random_state:
        Seed for reproducibility.
    """

    SUPPORTED_METRICS = ("brier", "auc")

    def __init__(
        self,
        metric: str = "brier",
        n_repeats: int = 5,
        threshold: float = 0.0,
        random_state: int | None = None,
    ) -> None:
        if metric not in self.SUPPORTED_METRICS:
            raise ValueError(
                f"metric must be one of {self.SUPPORTED_METRICS}, got {metric!r}"
            )
        if n_repeats < 1:
            raise ValueError(f"n_repeats must be >= 1, got {n_repeats}")
        self._metric = metric
        self._n_repeats = n_repeats
        self._threshold = threshold
        self._rng = np.random.RandomState(random_state)

    def select(
        self,
        model: object,
        X_val: pd.DataFrame,
        y_val: np.ndarray,
    ) -> list[str]:
        """Select features whose permutation degrades the scoring metric.

        Args:
            model: Fitted model with a ``predict_proba`` method.
            X_val: Validation features (DataFrame with named columns).
            y_val: Binary labels (0/1).

        Returns:
            List of selected feature names (importance > threshold).
        """
        base_score = self._score(model, X_val, y_val)
        importances: dict[str, float] = {}

        for col in X_val.columns:
            degradations: list[float] = []
            for _ in range(self._n_repeats):
                X_perm = X_val.copy()
                X_perm[col] = self._rng.permutation(X_perm[col].values)
                perm_score = self._score(model, X_perm, y_val)

                if self._metric == "brier":
                    # Brier: lower is better → permutation increases score
                    degradations.append(perm_score - base_score)
                else:
                    # AUC: higher is better → permutation decreases score
                    degradations.append(base_score - perm_score)

            importances[col] = float(np.mean(degradations))

        selected = [f for f, imp in importances.items() if imp > self._threshold]
        logger.info(
            "Permutation importance (%s): selected %d/%d features (threshold=%.4f)",
            self._metric,
            len(selected),
            len(X_val.columns),
            self._threshold,
        )
        return selected

    def compute_importances(
        self,
        model: object,
        X_val: pd.DataFrame,
        y_val: np.ndarray,
    ) -> dict[str, float]:
        """Compute importance scores without filtering.

        Returns dict of feature_name -> importance (positive = helpful).
        """
        base_score = self._score(model, X_val, y_val)
        importances: dict[str, float] = {}

        for col in X_val.columns:
            degradations: list[float] = []
            for _ in range(self._n_repeats):
                X_perm = X_val.copy()
                X_perm[col] = self._rng.permutation(X_perm[col].values)
                perm_score = self._score(model, X_perm, y_val)

                if self._metric == "brier":
                    degradations.append(perm_score - base_score)
                else:
                    degradations.append(base_score - perm_score)

            importances[col] = float(np.mean(degradations))

        return importances

    def _score(
        self,
        model: object,
        X: pd.DataFrame,
        y: np.ndarray,
    ) -> float:
        """Compute the scoring metric.

        For Brier: returns mean squared error of predicted probabilities.
        For AUC: returns ROC AUC score.
        """
        # Get predicted probabilities
        proba = model.predict_proba(X)  # type: ignore[attr-defined]
        if hasattr(proba, "shape") and len(proba.shape) == 2:
            proba = proba[:, 1]  # Binary classification → P(class=1)

        if self._metric == "brier":
            return float(np.mean((proba - y) ** 2))
        else:  # auc
            from sklearn.metrics import roc_auc_score

            return float(roc_auc_score(y, proba))
