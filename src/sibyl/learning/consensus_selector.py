"""Consensus feature selection via multi-model importance voting.

Trains N XGBoost models with different seeds on bootstrapped subsamples,
ranks features by importance within each model, and keeps features that
rank in the top-K% across a supermajority of models.

More stable than Boruta because:
- Rank-based scoring is scale-invariant (no shadow feature comparison)
- Bootstrap diversity averages out sampling noise
- Supermajority threshold ensures consistent signal

Reference: ensemble importance stability (Meinshausen & Bühlmann 2010).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class ConsensusResult:
    """Result of consensus feature selection."""

    selected: list[str]
    scores: dict[str, float]  # Per-feature consensus score in [0, 1]
    n_models: int
    threshold: float
    rank_cutoff_pct: float

    @property
    def rejected(self) -> list[str]:
        """Features below the consensus threshold."""
        return [f for f, s in self.scores.items() if s < self.threshold]


class ConsensusFeatureSelector:
    """Multi-model rank-based consensus feature selector.

    Algorithm:
        1. For each of N models (different seed + bootstrap subsample):
           a. Train XGBoost on ~80% subsample
           b. Rank features by gain importance
        2. For each feature, compute consensus_score = fraction of models
           where feature ranked in top ``rank_cutoff_pct``
        3. Keep features with consensus_score >= ``threshold``

    Usage::

        selector = ConsensusFeatureSelector(n_models=10)
        result = selector.run(X_train, y_train, feature_names)
        pruned = result.selected
    """

    def __init__(
        self,
        n_models: int = 10,
        threshold: float = 0.7,
        rank_cutoff_pct: float = 0.5,
        subsample_frac: float = 0.8,
        max_depth: int = 5,
        n_estimators: int = 100,
        random_state: int = 42,
        mode: str = "classification",
    ) -> None:
        self._n_models = n_models
        self._threshold = threshold
        self._rank_cutoff_pct = rank_cutoff_pct
        self._subsample_frac = subsample_frac
        self._max_depth = max_depth
        self._n_estimators = n_estimators
        self._random_state = random_state
        self._mode = mode

    def run(
        self,
        X: np.ndarray,
        y: np.ndarray,
        feature_names: list[str],
        sample_weight: np.ndarray | None = None,
    ) -> ConsensusResult:
        """Run consensus feature selection.

        Args:
            X: Training features (n_samples, n_features).
            y: Training labels.
            feature_names: Column names for X.
            sample_weight: Optional per-sample weights.

        Returns:
            ConsensusResult with selected features and scores.
        """
        import xgboost as xgb

        n_samples, n_features = X.shape
        if n_features != len(feature_names):
            raise ValueError(
                f"X has {n_features} columns but {len(feature_names)} feature names"
            )

        rng = np.random.default_rng(self._random_state)
        subsample_size = max(1, int(n_samples * self._subsample_frac))
        rank_cutoff = max(1, int(n_features * self._rank_cutoff_pct))

        # Track how many models each feature appears in top-K%
        vote_counts = np.zeros(n_features, dtype=int)
        importance_accum = np.zeros(n_features, dtype=float)

        for i in range(self._n_models):
            # Bootstrap subsample with replacement
            idx = rng.choice(n_samples, size=subsample_size, replace=True)
            X_sub = X[idx]
            y_sub = y[idx]
            w_sub = sample_weight[idx] if sample_weight is not None else None

            seed = self._random_state + i
            if self._mode == "regression":
                model = xgb.XGBRegressor(
                    max_depth=self._max_depth,
                    n_estimators=self._n_estimators,
                    random_state=seed,
                    verbosity=0,
                    tree_method="hist",
                )
            else:
                model = xgb.XGBClassifier(
                    max_depth=self._max_depth,
                    n_estimators=self._n_estimators,
                    random_state=seed,
                    verbosity=0,
                    eval_metric="logloss",
                    tree_method="hist",
                )

            fit_kwargs: dict[str, Any] = {}
            if w_sub is not None:
                fit_kwargs["sample_weight"] = w_sub

            model.fit(X_sub, y_sub, **fit_kwargs)

            # Rank features by importance (descending)
            importances = model.feature_importances_.astype(float)
            importance_accum += importances
            ranks = np.argsort(-importances)  # indices sorted by descending importance

            # Features in top rank_cutoff positions get a vote
            top_indices = ranks[:rank_cutoff]
            vote_counts[top_indices] += 1

        # Compute consensus scores
        consensus_scores = vote_counts / self._n_models
        mean_importance = importance_accum / self._n_models

        scores_dict = {
            f: float(consensus_scores[i]) for i, f in enumerate(feature_names)
        }

        # Select features meeting threshold
        selected = [
            f for i, f in enumerate(feature_names)
            if consensus_scores[i] >= self._threshold
        ]

        # Sort selected by mean importance (descending) for deterministic order
        selected.sort(key=lambda f: mean_importance[feature_names.index(f)], reverse=True)

        logger.info(
            "Consensus: %d/%d features selected (threshold=%.2f, %d models, top-%.0f%%)",
            len(selected), n_features, self._threshold,
            self._n_models, self._rank_cutoff_pct * 100,
        )

        return ConsensusResult(
            selected=selected,
            scores=scores_dict,
            n_models=self._n_models,
            threshold=self._threshold,
            rank_cutoff_pct=self._rank_cutoff_pct,
        )
