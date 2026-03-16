"""Leaf-conditional conformal prediction (LoBoost) for XGBoost via KMeans clustering.

Produces tighter prediction intervals by conditioning on tree leaf assignments
rather than using global quantiles.  Calibration samples are grouped by their
leaf-ID vectors using KMeans, and per-group nonconformity quantiles yield
**locally valid** intervals that adapt to model confidence.

Standalone module — does not import from ``conformal_prediction.py``.

Usage::

    cfg = ConformalGBDTConfig(alpha=0.10, n_leaf_groups=10)
    cp = ConformalGBDTPredictor(cfg)
    cp.fit(booster, X_cal, y_cal)
    intervals = cp.predict_interval(X_new)
    stats = cp.coverage_check(X_test, y_test)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConformalGBDTConfig:
    """Configuration for leaf-conditional conformal prediction.

    Attributes:
        alpha: Target miscoverage rate (e.g. 0.10 for 90% coverage).
        n_leaf_groups: Number of KMeans clusters over the leaf-ID matrix.
        min_samples_per_group: Minimum calibration samples in a group;
            groups below this threshold are merged with the nearest cluster.
        use_oob: Reserved — use OOB scores if available (not yet implemented).
    """

    alpha: float = 0.10
    n_leaf_groups: int = 10
    min_samples_per_group: int = 20
    use_oob: bool = False


@dataclass(frozen=True)
class ConformalGBDTInterval:
    """A single leaf-conditional prediction interval.

    Attributes:
        lower: Lower bound of the interval.
        upper: Upper bound of the interval.
        alpha: Miscoverage level used for this interval.
        leaf_group: The KMeans cluster assignment for this sample.
        width: ``upper - lower``.
    """

    lower: float
    upper: float
    alpha: float
    leaf_group: int
    width: float


# ---------------------------------------------------------------------------
# Predictor
# ---------------------------------------------------------------------------


class ConformalGBDTPredictor:
    """Leaf-conditional conformal predictor using KMeans on XGBoost leaf IDs.

    Workflow
    --------
    1. ``fit(model, X_cal, y_cal)`` — cluster calibration samples by leaf
       assignments, compute per-group nonconformity quantiles.
    2. ``predict_interval(X)`` — assign new samples to clusters and return
       group-specific intervals.
    3. ``coverage_check(X_test, y_test)`` — empirical coverage statistics.
    """

    def __init__(self, config: ConformalGBDTConfig | None = None) -> None:
        self._config = config or ConformalGBDTConfig()
        self._model: Any = None
        self._kmeans: Any = None
        self._group_quantiles: dict[int, float] = {}
        self._global_quantile: float = 0.0
        self._fitted = False

    # -- public properties --------------------------------------------------

    @property
    def config(self) -> ConformalGBDTConfig:
        return self._config

    @property
    def fitted(self) -> bool:
        return self._fitted

    @property
    def group_quantiles(self) -> dict[int, float]:
        return dict(self._group_quantiles)

    @property
    def global_quantile(self) -> float:
        return self._global_quantile

    # -- fit ----------------------------------------------------------------

    def fit(
        self,
        model: Any,
        X_cal: np.ndarray,
        y_cal: np.ndarray,
    ) -> None:
        """Fit on calibration data using a trained XGBoost Booster.

        Parameters
        ----------
        model:
            An ``xgb.Booster`` (or sklearn wrapper with ``.get_booster()``).
        X_cal:
            Calibration features, shape ``(n_samples, n_features)``.
        y_cal:
            Calibration targets, shape ``(n_samples,)``.
        """
        import xgboost as xgb

        booster = model.get_booster() if hasattr(model, "get_booster") else model

        dmat = xgb.DMatrix(np.asarray(X_cal))
        preds = booster.predict(dmat)
        y_arr = np.asarray(y_cal, dtype=np.float64)
        scores = np.abs(y_arr - preds)

        leaf_ids = self._extract_leaf_ids(booster, np.asarray(X_cal))
        groups = self._cluster_leaves(leaf_ids, scores)
        self._group_quantiles = self._compute_group_quantiles(scores, groups)

        # Global fallback quantile
        n = len(scores)
        q_level = min(math.ceil((n + 1) * (1 - self._config.alpha)) / n, 1.0)
        self._global_quantile = float(np.quantile(scores, q_level))

        self._model = booster
        self._fitted = True

        logger.info(
            "ConformalGBDT fitted: n=%d, groups=%d, global_q=%.4f, alpha=%.3f",
            n,
            len(self._group_quantiles),
            self._global_quantile,
            self._config.alpha,
        )

    # -- predict ------------------------------------------------------------

    def predict_interval(
        self,
        X: np.ndarray,
    ) -> list[ConformalGBDTInterval]:
        """Produce leaf-conditional prediction intervals for new samples.

        Parameters
        ----------
        X:
            Feature matrix, shape ``(n_samples, n_features)``.

        Returns
        -------
        List of ``ConformalGBDTInterval``, one per sample.
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before predict_interval()")

        import xgboost as xgb

        X_arr = np.asarray(X)
        if X_arr.ndim == 1:
            X_arr = X_arr.reshape(1, -1)

        dmat = xgb.DMatrix(X_arr)
        preds = self._model.predict(dmat)
        leaf_ids = self._extract_leaf_ids(self._model, X_arr)
        groups = self._kmeans.predict(leaf_ids.astype(np.float64))

        intervals: list[ConformalGBDTInterval] = []
        for i in range(len(preds)):
            g = int(groups[i])
            q_hat = self._group_quantiles.get(g, self._global_quantile)
            lower = float(preds[i] - q_hat)
            upper = float(preds[i] + q_hat)
            intervals.append(
                ConformalGBDTInterval(
                    lower=lower,
                    upper=upper,
                    alpha=self._config.alpha,
                    leaf_group=g,
                    width=upper - lower,
                )
            )
        return intervals

    # -- coverage check -----------------------------------------------------

    def coverage_check(
        self,
        X_test: np.ndarray,
        y_test: np.ndarray,
    ) -> dict[str, float]:
        """Compute empirical coverage and average interval width.

        Returns
        -------
        Dict with keys ``"coverage"``, ``"avg_width"``, ``"n_groups_used"``.
        """
        intervals = self.predict_interval(X_test)
        y_arr = np.asarray(y_test, dtype=np.float64)

        covered = sum(1 for iv, y in zip(intervals, y_arr) if iv.lower <= y <= iv.upper)
        widths = [iv.width for iv in intervals]
        groups_used = len({iv.leaf_group for iv in intervals})

        return {
            "coverage": covered / len(y_arr) if len(y_arr) > 0 else 0.0,
            "avg_width": float(np.mean(widths)) if widths else 0.0,
            "n_groups_used": float(groups_used),
        }

    # -- internals ----------------------------------------------------------

    def _extract_leaf_ids(
        self,
        model: Any,
        X: np.ndarray,
    ) -> np.ndarray:
        """Return leaf-ID matrix of shape ``(n_samples, n_trees)``."""
        import xgboost as xgb

        dmat = xgb.DMatrix(X)
        leaf_ids = np.asarray(model.predict(dmat, pred_leaf=True))
        if leaf_ids.ndim == 1:
            leaf_ids = leaf_ids.reshape(-1, 1)
        return leaf_ids

    def _cluster_leaves(
        self,
        leaf_ids: np.ndarray,
        scores: np.ndarray,
    ) -> np.ndarray:
        """Cluster leaf-ID vectors via KMeans.

        If any resulting cluster has fewer than ``min_samples_per_group``
        members, reduce ``n_clusters`` and re-cluster until all groups meet
        the threshold (or we fall back to a single group).

        Returns
        -------
        Group labels, shape ``(n_samples,)``.
        """
        from sklearn.cluster import KMeans

        n_samples = leaf_ids.shape[0]
        leaf_float = leaf_ids.astype(np.float64)

        n_clusters = min(self._config.n_leaf_groups, n_samples)

        while n_clusters > 1:
            km = KMeans(
                n_clusters=n_clusters,
                random_state=42,
                n_init=10,
            )
            labels = np.asarray(km.fit_predict(leaf_float))

            # Check minimum group size
            _, counts = np.unique(labels, return_counts=True)
            if counts.min() >= self._config.min_samples_per_group:
                self._kmeans = km
                return labels

            # Reduce clusters and retry
            n_clusters -= 1

        # Fallback: single group
        km = KMeans(n_clusters=1, random_state=42, n_init=10)
        labels = np.asarray(km.fit_predict(leaf_float))
        self._kmeans = km
        return labels

    def _compute_group_quantiles(
        self,
        scores: np.ndarray,
        groups: np.ndarray,
    ) -> dict[int, float]:
        """Compute per-group nonconformity quantiles.

        For each group g with n_g members, the quantile level is
        ``ceil((n_g + 1) * (1 - alpha)) / n_g``.
        """
        alpha = self._config.alpha
        quantiles: dict[int, float] = {}

        for g in np.unique(groups):
            mask = groups == g
            group_scores = scores[mask]
            n_g = len(group_scores)
            q_level = min(math.ceil((n_g + 1) * (1 - alpha)) / n_g, 1.0)
            quantiles[int(g)] = float(np.quantile(group_scores, q_level))

        return quantiles
