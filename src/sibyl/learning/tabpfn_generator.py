"""TabPFN predictions as meta-features for XGBoost stacking.

Uses TabPFN's in-context learning to generate probabilistic meta-features
(mean prediction, prediction variance across ensemble members) that capture
TabPFN's implicit prior over small tabular datasets.  When TabPFN is not
installed, falls back to k-NN distance-based meta-features that approximate
the same local-neighbourhood signal.

Reference:
    Hollmann, N., Müller, S., Eggensperger, K. & Hutter, F. (2023).
    "TabPFN: A Transformer That Solves Small Tabular Classification
    Problems in a Second." ICLR 2023.

Usage::

    from sibyl.learning.tabpfn_generator import (
        TabPFNFeatureGenerator,
        TabPFNGeneratorConfig,
    )

    gen = TabPFNFeatureGenerator(TabPFNGeneratorConfig(n_ensemble=5))
    gen.fit(X_train, y_train)
    meta = gen.transform(X_test)
    names = gen.get_feature_names()
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import structlog

logger = structlog.get_logger(__name__)

_VALID_OUTPUT_TYPES = ("prob", "logit", "both")


# ---------------------------------------------------------------------------
# Config & result dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TabPFNGeneratorConfig:
    """Configuration for TabPFN meta-feature generation.

    Attributes:
        n_ensemble: Number of TabPFN sub-models to run for variance estimation.
        output_type: Which features to emit — ``"prob"`` (mean/std of
            predicted probabilities), ``"logit"`` (mean/std of log-odds),
            or ``"both"``.
        feature_prefix: String prepended to generated feature names.
        max_features: Maximum input features (TabPFN limit).
        max_samples: Maximum training samples stored (TabPFN limit).
    """

    n_ensemble: int = 5
    output_type: str = "prob"
    feature_prefix: str = "tabpfn_"
    max_features: int = 100
    max_samples: int = 1024


@dataclass
class TabPFNFeatureResult:
    """Result container for generated meta-features."""

    features: np.ndarray  # (n_samples, n_generated_features)
    feature_names: list[str] = field(default_factory=list)
    n_features_generated: int = 0
    tabpfn_available: bool = False


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------


class TabPFNFeatureGenerator:
    """Generate meta-features from TabPFN ensemble predictions or k-NN fallback.

    TabPFN (Hollmann et al., 2023) is a prior-data fitted network that
    performs in-context learning on small tabular datasets.  This generator
    runs *n_ensemble* TabPFN predictions with different internal
    configurations and extracts the mean and standard deviation of the
    predicted probabilities (and/or logits) as stacking features for a
    downstream XGBoost model.

    When ``tabpfn`` is not installed the generator transparently falls back
    to k-nearest-neighbour distance-based features that capture similar
    local-neighbourhood information:

    * mean distance to the *k* nearest positive examples
    * mean distance to the *k* nearest negative examples
    * ratio of positive-to-negative mean distance
    * fraction of the *k* nearest neighbours that are positive

    Parameters
    ----------
    config : TabPFNGeneratorConfig or None
        If *None*, uses default configuration.
    """

    _K_NEIGHBOURS: int = 5  # k for kNN fallback

    def __init__(self, config: TabPFNGeneratorConfig | None = None) -> None:
        self.config = config or TabPFNGeneratorConfig()
        if self.config.output_type not in _VALID_OUTPUT_TYPES:
            raise ValueError(
                f"output_type must be one of {_VALID_OUTPUT_TYPES}, "
                f"got '{self.config.output_type}'"
            )
        self._fitted: bool = False
        self._train_X: np.ndarray | None = None
        self._train_y: np.ndarray | None = None
        self._tabpfn_available: bool | None = None  # lazy-checked

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
    ) -> TabPFNFeatureGenerator:
        """Store training data for later in-context prediction.

        Subsamples to ``config.max_samples`` and truncates features to
        ``config.max_features`` if the input exceeds TabPFN limits.

        Returns *self* for method chaining.
        """
        X = np.asarray(X_train, dtype=np.float64)
        y = np.asarray(y_train, dtype=np.float64).ravel()

        if X.ndim != 2:
            raise ValueError(f"X_train must be 2-D, got {X.ndim}-D")
        if len(X) != len(y):
            raise ValueError(
                f"X_train and y_train length mismatch: {len(X)} vs {len(y)}"
            )
        if len(X) == 0:
            raise ValueError("Training data must not be empty")

        # Truncate features
        if X.shape[1] > self.config.max_features:
            logger.info(
                "Truncating features",
                original=X.shape[1],
                max=self.config.max_features,
            )
            X = X[:, : self.config.max_features]

        # Subsample rows
        X, y = self._subsample(X, y)

        self._train_X = X
        self._train_y = y
        self._fitted = True
        logger.info(
            "TabPFNFeatureGenerator fitted",
            n_samples=len(X),
            n_features=X.shape[1],
        )
        return self

    def transform(self, X: np.ndarray) -> np.ndarray:
        """Generate meta-features for new data.

        Returns
        -------
        np.ndarray
            Array of shape ``(n_samples, n_generated_features)``.
        """
        if not self._fitted:
            raise RuntimeError(
                "TabPFNFeatureGenerator has not been fitted yet — call fit() first"
            )

        X = np.asarray(X, dtype=np.float64)
        if X.ndim != 2:
            raise ValueError(f"X must be 2-D, got {X.ndim}-D")

        # Truncate features to match training
        assert self._train_X is not None
        n_train_feats = self._train_X.shape[1]
        if X.shape[1] > n_train_feats:
            X = X[:, :n_train_feats]
        elif X.shape[1] < n_train_feats:
            # Pad with zeros if fewer features provided
            pad = np.zeros((X.shape[0], n_train_feats - X.shape[1]))
            X = np.hstack([X, pad])

        if self._is_tabpfn_available():
            return self._tabpfn_ensemble(X)
        else:
            return self._knn_fallback(X)

    def fit_transform(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
    ) -> np.ndarray:
        """Convenience: fit then transform the training data itself."""
        return self.fit(X_train, y_train).transform(X_train)

    def get_feature_names(self) -> list[str]:
        """Return the list of generated feature names."""
        prefix = self.config.feature_prefix
        names: list[str] = []
        otype = self.config.output_type

        if otype in ("prob", "both"):
            names.extend([f"{prefix}prob_mean", f"{prefix}prob_std"])
        if otype in ("logit", "both"):
            names.extend([f"{prefix}logit_mean", f"{prefix}logit_std"])

        if not self._is_tabpfn_available():
            # Fallback features replace TabPFN features
            names = [
                f"{prefix}knn_dist_pos",
                f"{prefix}knn_dist_neg",
                f"{prefix}knn_ratio",
                f"{prefix}knn_frac_pos",
            ]

        return names

    def generate(
        self,
        X: np.ndarray,
    ) -> TabPFNFeatureResult:
        """Full pipeline: transform and wrap in a result object."""
        features = self.transform(X)
        names = self.get_feature_names()
        return TabPFNFeatureResult(
            features=features,
            feature_names=names,
            n_features_generated=features.shape[1],
            tabpfn_available=self._is_tabpfn_available(),
        )

    # ------------------------------------------------------------------
    # TabPFN path
    # ------------------------------------------------------------------

    def _is_tabpfn_available(self) -> bool:
        """Check (once) whether tabpfn can be imported."""
        if self._tabpfn_available is None:
            try:
                import tabpfn  # noqa: F401

                self._tabpfn_available = True
            except ImportError:
                self._tabpfn_available = False
                logger.debug("tabpfn not installed — using k-NN fallback")
        return self._tabpfn_available

    def _tabpfn_predict(self, X: np.ndarray) -> np.ndarray:
        """Run a single TabPFN prediction; returns P(Y=1) per sample."""
        from tabpfn import TabPFNClassifier

        assert self._train_X is not None and self._train_y is not None
        clf: Any = TabPFNClassifier(n_ensemble=1)
        clf.fit(self._train_X, self._train_y)
        proba = clf.predict_proba(X)
        # TabPFN returns (n_samples, 2) — take P(Y=1)
        if proba.ndim == 2 and proba.shape[1] >= 2:
            return proba[:, 1].astype(np.float64)
        return proba.ravel().astype(np.float64)

    def _tabpfn_ensemble(self, X: np.ndarray) -> np.ndarray:
        """Run *n_ensemble* TabPFN predictions and aggregate statistics."""
        preds: list[np.ndarray] = []
        for _ in range(self.config.n_ensemble):
            p = self._tabpfn_predict(X)
            preds.append(p)

        prob_stack = np.column_stack(preds)  # (n_samples, n_ensemble)
        prob_mean = prob_stack.mean(axis=1, keepdims=True)
        prob_std = prob_stack.std(axis=1, keepdims=True)

        eps = 1e-7
        logit_stack = np.log(
            np.clip(prob_stack, eps, 1.0 - eps)
            / np.clip(1.0 - prob_stack, eps, 1.0 - eps)
        )
        logit_mean = logit_stack.mean(axis=1, keepdims=True)
        logit_std = logit_stack.std(axis=1, keepdims=True)

        otype = self.config.output_type
        parts: list[np.ndarray] = []
        if otype in ("prob", "both"):
            parts.extend([prob_mean, prob_std])
        if otype in ("logit", "both"):
            parts.extend([logit_mean, logit_std])

        return np.hstack(parts)

    # ------------------------------------------------------------------
    # k-NN fallback
    # ------------------------------------------------------------------

    def _knn_fallback(self, X: np.ndarray) -> np.ndarray:
        """k-NN distance-based meta-features when TabPFN is unavailable.

        For each query point compute:
        1. Mean Euclidean distance to the *k* nearest positive training examples.
        2. Mean Euclidean distance to the *k* nearest negative training examples.
        3. Ratio (dist_pos / (dist_neg + eps)).
        4. Fraction of *k* overall nearest neighbours that are positive.

        Returns array of shape ``(n_samples, 4)``.
        """
        assert self._train_X is not None and self._train_y is not None

        train_X = self._train_X
        train_y = self._train_y
        k = min(self._K_NEIGHBOURS, len(train_X))

        pos_mask = train_y == 1
        neg_mask = ~pos_mask

        n_pos = int(pos_mask.sum())
        n_neg = int(neg_mask.sum())
        k_pos = min(k, max(n_pos, 1))
        k_neg = min(k, max(n_neg, 1))

        n = X.shape[0]
        dist_pos_arr = np.zeros(n)
        dist_neg_arr = np.zeros(n)
        frac_pos_arr = np.zeros(n)

        eps = 1e-10

        for i in range(n):
            xi = X[i]

            # Distances to all training points
            dists = np.linalg.norm(train_X - xi, axis=1)

            # Positive neighbours
            if n_pos > 0:
                d_pos = dists[pos_mask]
                top_pos = np.sort(d_pos)[:k_pos]
                dist_pos_arr[i] = top_pos.mean()
            else:
                dist_pos_arr[i] = 0.0

            # Negative neighbours
            if n_neg > 0:
                d_neg = dists[neg_mask]
                top_neg = np.sort(d_neg)[:k_neg]
                dist_neg_arr[i] = top_neg.mean()
            else:
                dist_neg_arr[i] = 0.0

            # Overall k-NN class fraction
            k_all = min(k, len(dists))
            nn_idx = np.argsort(dists)[:k_all]
            frac_pos_arr[i] = train_y[nn_idx].mean()

        ratio_arr = dist_pos_arr / (dist_neg_arr + eps)

        return np.column_stack([dist_pos_arr, dist_neg_arr, ratio_arr, frac_pos_arr])

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _subsample(
        self,
        X: np.ndarray,
        y: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Subsample to ``config.max_samples`` rows if needed.

        Uses deterministic seed for reproducibility and preserves class
        balance via stratified sampling.
        """
        if len(X) <= self.config.max_samples:
            return X, y

        rng = np.random.default_rng(42)
        n = self.config.max_samples

        # Stratified: keep class proportions
        classes = np.unique(y)
        indices: list[int] = []
        for c in classes:
            c_idx = np.where(y == c)[0]
            n_c = max(1, int(round(n * len(c_idx) / len(y))))
            chosen = rng.choice(c_idx, size=min(n_c, len(c_idx)), replace=False)
            indices.extend(chosen.tolist())

        # Trim to exactly max_samples if rounding gave more
        if len(indices) > n:
            indices = indices[:n]

        indices_arr = np.array(sorted(indices))
        logger.info(
            "Subsampled training data",
            original=len(X),
            subsampled=len(indices_arr),
        )
        return X[indices_arr], y[indices_arr]
