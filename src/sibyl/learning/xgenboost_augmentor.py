"""XGBoost leaf-based synthetic data generation.

Trains an XGBoost classifier to partition the feature space into leaf
nodes, then generates synthetic samples by selecting original data points
within each leaf and perturbing them with Gaussian noise.  The tree
structure acts as an adaptive partition of the input space, ensuring that
synthetic samples remain within locally homogeneous regions — the same
principle underlying the "data augmentation via trees" family of methods.

Reference:
    Watson, D. et al. (2023). "Adversarial Random Forests for Density
    Estimation and Generative Modeling." AISTATS.

Usage:
    from sibyl.learning.xgenboost_augmentor import (
        XGenBoostAugmentor,
        XGenBoostConfig,
    )

    aug = XGenBoostAugmentor(XGenBoostConfig(n_synthetic=500))
    result = aug.fit_generate(X_train, y_train)
    # result.synthetic_X, result.synthetic_y — augmented data
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class XGenBoostConfig:
    """Configuration for XGBoost leaf-based synthetic data generation."""

    n_synthetic: int = 1000
    noise_scale: float = 0.1
    max_depth: int = 4
    n_estimators: int = 50
    min_samples_per_leaf: int = 5
    random_seed: int = 42


@dataclass
class XGenBoostResult:
    """Result of synthetic data generation."""

    synthetic_X: np.ndarray
    synthetic_y: np.ndarray
    n_generated: int
    n_leaves_used: int
    leaf_distribution: dict[int, int] = field(default_factory=dict)


class XGenBoostAugmentor:
    """Generate synthetic tabular data using XGBoost leaf partitions.

    The augmentor trains an XGBoost classifier to learn the decision
    boundary, then uses the induced leaf assignments as an adaptive
    partitioning of the feature space.  New samples are created by
    randomly selecting an original sample within a leaf and adding
    Gaussian noise scaled by ``config.noise_scale``.

    This preserves the local structure of the data — synthetic points
    stay within regions where the tree model considers them homogeneous
    with respect to the target variable.

    Parameters
    ----------
    config : XGenBoostConfig | None
        Configuration object.  Uses defaults if *None*.
    """

    def __init__(self, config: XGenBoostConfig | None = None) -> None:
        self.config = config or XGenBoostConfig()
        self._model: Any = None
        self._leaf_data: dict[int, tuple[np.ndarray, np.ndarray]] | None = None

    # -- Public API -----------------------------------------------------------

    def fit(self, X: np.ndarray, y: np.ndarray) -> XGenBoostAugmentor:
        """Train XGBoost and extract leaf-based data groups.

        Parameters
        ----------
        X : np.ndarray
            Feature matrix, shape ``(n_samples, n_features)``.
        y : np.ndarray
            Binary labels ``{0, 1}``, shape ``(n_samples,)``.

        Returns
        -------
        XGenBoostAugmentor
            *self*, for method chaining.
        """
        import xgboost as xgb

        X = np.asarray(X, dtype=np.float32)
        y = np.asarray(y).ravel()

        self._model = xgb.XGBClassifier(
            n_estimators=self.config.n_estimators,
            max_depth=self.config.max_depth,
            use_label_encoder=False,
            eval_metric="logloss",
            verbosity=0,
        )
        self._model.fit(X, y)

        leaf_ids = self._extract_leaf_assignments(X)
        self._leaf_data = self._group_by_leaf(X, y, leaf_ids)

        logger.info(
            "XGenBoostAugmentor fitted: %d samples -> %d leaves (min_samples=%d)",
            len(X),
            len(self._leaf_data),
            self.config.min_samples_per_leaf,
        )
        return self

    def generate(self, n: int | None = None) -> XGenBoostResult:
        """Generate synthetic samples from fitted leaf partitions.

        Parameters
        ----------
        n : int | None
            Number of synthetic samples.  Defaults to
            ``config.n_synthetic``.

        Returns
        -------
        XGenBoostResult
            Generated features, labels, and diagnostics.

        Raises
        ------
        RuntimeError
            If :meth:`fit` has not been called.
        """
        if self._leaf_data is None:
            raise RuntimeError(
                "XGenBoostAugmentor has not been fitted. Call fit() first."
            )

        n_samples = n if n is not None else self.config.n_synthetic

        # Filter leaves with enough samples
        eligible: dict[int, tuple[np.ndarray, np.ndarray]] = {
            lid: (lx, ly)
            for lid, (lx, ly) in self._leaf_data.items()
            if len(lx) >= self.config.min_samples_per_leaf
        }

        if not eligible:
            # Fall back to all leaves if none meet the minimum
            eligible = dict(self._leaf_data)

        # Weight leaf selection by leaf size
        leaf_ids_list = list(eligible.keys())
        leaf_sizes = np.array([len(eligible[lid][0]) for lid in leaf_ids_list])
        leaf_probs = leaf_sizes / leaf_sizes.sum()

        # Draw leaf assignments for each synthetic sample
        rng = np.random.default_rng(self.config.random_seed)
        chosen_leaves = rng.choice(
            len(leaf_ids_list), size=n_samples, p=leaf_probs
        )

        # Count samples per leaf
        leaf_distribution: dict[int, int] = {}
        for idx in chosen_leaves:
            lid = leaf_ids_list[idx]
            leaf_distribution[lid] = leaf_distribution.get(lid, 0) + 1

        # Generate from each leaf
        all_X: list[np.ndarray] = []
        all_y: list[np.ndarray] = []
        for lid, count in leaf_distribution.items():
            leaf_X, leaf_y = eligible[lid]
            syn_X, syn_y = self._generate_from_leaf(leaf_X, leaf_y, count)
            all_X.append(syn_X)
            all_y.append(syn_y)

        synthetic_X = np.concatenate(all_X, axis=0)
        synthetic_y = np.concatenate(all_y, axis=0)

        logger.info(
            "Generated %d synthetic samples from %d leaves",
            len(synthetic_X),
            len(leaf_distribution),
        )

        return XGenBoostResult(
            synthetic_X=synthetic_X,
            synthetic_y=synthetic_y,
            n_generated=len(synthetic_X),
            n_leaves_used=len(leaf_distribution),
            leaf_distribution=leaf_distribution,
        )

    def fit_generate(
        self,
        X: np.ndarray,
        y: np.ndarray,
        n: int | None = None,
    ) -> XGenBoostResult:
        """Convenience: fit the augmentor and generate in one call.

        Parameters
        ----------
        X : np.ndarray
            Feature matrix, shape ``(n_samples, n_features)``.
        y : np.ndarray
            Binary labels ``{0, 1}``, shape ``(n_samples,)``.
        n : int | None
            Number of synthetic samples.

        Returns
        -------
        XGenBoostResult
        """
        self.fit(X, y)
        return self.generate(n)

    # -- Internal helpers -----------------------------------------------------

    def _extract_leaf_assignments(self, X: np.ndarray) -> np.ndarray:
        """Hash multi-tree leaf indices into a single integer per sample.

        Uses ``model.apply()`` to get the leaf node index for each tree,
        then hashes the tuple of leaf indices to produce a single
        partition identifier per sample.

        Parameters
        ----------
        X : np.ndarray
            Feature matrix, shape ``(n_samples, n_features)``.

        Returns
        -------
        np.ndarray
            Integer leaf IDs, shape ``(n_samples,)``.
        """
        # apply() returns shape (n_samples, n_estimators)
        leaf_matrix = self._model.apply(X)
        if leaf_matrix.ndim == 1:
            return leaf_matrix.astype(np.int64)

        # Hash each row to a single integer
        leaf_ids = np.array(
            [hash(tuple(row)) for row in leaf_matrix], dtype=np.int64
        )
        return leaf_ids

    def _group_by_leaf(
        self,
        X: np.ndarray,
        y: np.ndarray,
        leaf_ids: np.ndarray,
    ) -> dict[int, tuple[np.ndarray, np.ndarray]]:
        """Group samples by their leaf partition ID.

        Parameters
        ----------
        X : np.ndarray
            Feature matrix.
        y : np.ndarray
            Labels.
        leaf_ids : np.ndarray
            Per-sample leaf IDs from :meth:`_extract_leaf_assignments`.

        Returns
        -------
        dict[int, tuple[np.ndarray, np.ndarray]]
            Mapping from leaf ID to ``(X_subset, y_subset)``.
        """
        groups: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        unique_ids = np.unique(leaf_ids)
        for lid in unique_ids:
            mask = leaf_ids == lid
            groups[int(lid)] = (X[mask], y[mask])
        return groups

    def _generate_from_leaf(
        self,
        leaf_X: np.ndarray,
        leaf_y: np.ndarray,
        n: int,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Generate *n* synthetic samples from a single leaf partition.

        Randomly selects original samples (with replacement) and adds
        zero-mean Gaussian noise with standard deviation
        ``config.noise_scale`` to each feature.

        Parameters
        ----------
        leaf_X : np.ndarray
            Original features in this leaf, shape ``(m, d)``.
        leaf_y : np.ndarray
            Original labels in this leaf, shape ``(m,)``.
        n : int
            Number of synthetic samples to generate.

        Returns
        -------
        tuple[np.ndarray, np.ndarray]
            ``(synthetic_X, synthetic_y)``
        """
        rng = np.random.default_rng(self.config.random_seed)
        indices = rng.integers(0, len(leaf_X), size=n)
        base_X = leaf_X[indices].copy()
        base_y = leaf_y[indices].copy()

        noise = rng.normal(0.0, self.config.noise_scale, size=base_X.shape)
        synthetic_X = base_X + noise

        return synthetic_X, base_y
