"""Boruta-SHAP feature selection for principled feature pruning.

Boruta (Kursa & Rudnicki 2010) creates shadow features by shuffling
each real feature column, trains a model on real + shadow features,
then tests whether each real feature is more important than the
maximum shadow importance. Features that consistently beat their
shadows are "confirmed"; others are "rejected" or "tentative."

This implementation uses SHAP values instead of built-in XGBoost
importance for more accurate feature attribution.

Dependency: ``shap`` (optional, in ``sibyl[crypto-ml]`` extras).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class BorutaResult:
    """Result of Boruta-SHAP feature selection."""

    confirmed: list[str]  # Features confirmed important
    rejected: list[str]  # Features confirmed unimportant
    tentative: list[str]  # Undecided features (optional keep)
    importance_scores: dict[str, float]  # Mean |SHAP| per feature
    shadow_threshold: float  # Max shadow importance across iterations
    n_iterations: int  # How many Boruta iterations ran

    @property
    def selected(self) -> list[str]:
        """Confirmed features (recommended subset)."""
        return list(self.confirmed)

    @property
    def selected_with_tentative(self) -> list[str]:
        """Confirmed + tentative (conservative -- keeps uncertain features)."""
        return list(self.confirmed) + list(self.tentative)


class BorutaSHAPSelector:
    """Boruta feature selection using SHAP importance values.

    Algorithm:
        1. Create shadow features by permuting each real feature
        2. Train model on [real | shadow] features
        3. Compute SHAP values for all features
        4. Record whether each real feature's |SHAP| > max(shadow |SHAP|)
        5. Repeat for ``n_iterations``
        6. Use binomial test: feature is "confirmed" if it beats shadows
           more than expected by chance (> 50% + margin)

    Usage::

        selector = BorutaSHAPSelector(n_iterations=20)
        result = selector.run(X_train, y_train, feature_names)
        pruned_features = result.selected
    """

    def __init__(
        self,
        n_iterations: int = 20,
        confirmation_threshold: float = 0.6,  # Must beat shadow in >60% of iterations
        tentative_threshold: float = 0.4,  # Below this: rejected; between: tentative
        max_depth: int = 5,
        n_estimators: int = 100,
        random_state: int = 42,
        mode: str = "classification",  # "classification" or "regression"
    ) -> None:
        self._n_iterations = n_iterations
        self._confirmation_threshold = confirmation_threshold
        self._tentative_threshold = tentative_threshold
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
    ) -> BorutaResult:
        """Run Boruta-SHAP feature selection.

        Args:
            X: Training features array (n_samples, n_features).
            y: Training labels (binary 0/1 or continuous).
            feature_names: Names for each column of X.
            sample_weight: Optional sample weights for training.

        Returns:
            BorutaResult with confirmed/rejected/tentative features.

        Raises:
            ImportError: If shap or xgboost are not installed.
        """
        try:
            import shap
        except ImportError:
            raise ImportError(
                "shap is required for Boruta-SHAP feature selection. "
                "Install with: pip install 'sibyl[crypto-ml]'"
            ) from None

        import xgboost as xgb

        n_features = X.shape[1]
        if n_features != len(feature_names):
            raise ValueError(
                f"X has {n_features} columns but {len(feature_names)} feature names"
            )

        rng = np.random.default_rng(self._random_state)

        # Track how many times each feature beats max shadow importance
        hit_counts = np.zeros(n_features, dtype=int)
        importance_accum = np.zeros(n_features, dtype=float)
        shadow_max_accum = 0.0

        for iteration in range(self._n_iterations):
            # 1. Create shadow features by permuting each column independently
            X_shadow = X.copy()
            for col in range(n_features):
                rng.shuffle(X_shadow[:, col])

            # 2. Concatenate [real | shadow]
            X_combined = np.hstack([X, X_shadow])

            # 3. Train model
            if self._mode == "regression":
                model = xgb.XGBRegressor(
                    max_depth=self._max_depth,
                    n_estimators=self._n_estimators,
                    learning_rate=0.1,
                    random_state=self._random_state + iteration,
                    verbosity=0,
                )
            else:
                model = xgb.XGBClassifier(
                    max_depth=self._max_depth,
                    n_estimators=self._n_estimators,
                    learning_rate=0.1,
                    random_state=self._random_state + iteration,
                    verbosity=0,
                )

            fit_kwargs: dict[str, Any] = {"verbose": False}
            if sample_weight is not None:
                fit_kwargs["sample_weight"] = sample_weight
            model.fit(X_combined, y, **fit_kwargs)

            # 4. Compute SHAP values using TreeExplainer (fast for tree models)
            explainer = shap.TreeExplainer(model)
            shap_values = explainer.shap_values(X_combined)

            # Handle SHAP values format:
            # - In classification, shap_values may be list [class0, class1]
            # - In regression or some XGB versions, it's just an array (n_samples, n_features)
            if isinstance(shap_values, list):
                if self._mode == "classification" and len(shap_values) > 1:
                    shap_values = shap_values[1]  # Use class 1
                else:
                    shap_values = shap_values[0]

            # Mean absolute SHAP per feature
            mean_abs_shap = np.mean(np.abs(shap_values), axis=0)

            real_importance = mean_abs_shap[:n_features]
            shadow_importance = mean_abs_shap[n_features:]
            shadow_max = (
                float(np.max(shadow_importance)) if len(shadow_importance) > 0 else 0.0
            )

            # 5. Record hits
            for j in range(n_features):
                if real_importance[j] > shadow_max:
                    hit_counts[j] += 1

            importance_accum += real_importance
            shadow_max_accum += shadow_max

            logger.debug(
                "Boruta iteration %d/%d: shadow_max=%.4f, hits=%s",
                iteration + 1,
                self._n_iterations,
                shadow_max,
                hit_counts.tolist(),
            )

        # 6. Classify features
        hit_fractions = hit_counts / self._n_iterations
        avg_importance = importance_accum / self._n_iterations
        avg_shadow_max = shadow_max_accum / self._n_iterations

        confirmed: list[str] = []
        rejected: list[str] = []
        tentative: list[str] = []
        importance_scores: dict[str, float] = {}

        for j, name in enumerate(feature_names):
            importance_scores[name] = float(avg_importance[j])
            frac = hit_fractions[j]
            if frac >= self._confirmation_threshold:
                confirmed.append(name)
            elif frac < self._tentative_threshold:
                rejected.append(name)
            else:
                tentative.append(name)

        logger.info(
            "Boruta-SHAP complete (%s): %d confirmed, %d rejected, %d tentative "
            "(threshold=%.1f%%, shadow_max=%.4f)",
            self._mode,
            len(confirmed),
            len(rejected),
            len(tentative),
            self._confirmation_threshold * 100,
            avg_shadow_max,
        )

        return BorutaResult(
            confirmed=confirmed,
            rejected=rejected,
            tentative=tentative,
            importance_scores=importance_scores,
            shadow_threshold=avg_shadow_max,
            n_iterations=self._n_iterations,
        )

    def run_without_shap(
        self,
        X: np.ndarray,
        y: np.ndarray,
        feature_names: list[str],
        sample_weight: np.ndarray | None = None,
    ) -> BorutaResult:
        """Fallback: Boruta using XGBoost gain importance (no SHAP needed).

        Useful when shap is not installed but you still want
        shadow-based feature selection.
        """
        import xgboost as xgb

        n_features = X.shape[1]
        if n_features != len(feature_names):
            raise ValueError(
                f"X has {n_features} columns but {len(feature_names)} feature names"
            )
        rng = np.random.default_rng(self._random_state)

        hit_counts = np.zeros(n_features, dtype=int)
        importance_accum = np.zeros(n_features, dtype=float)
        shadow_max_accum = 0.0

        for iteration in range(self._n_iterations):
            X_shadow = X.copy()
            for col in range(n_features):
                rng.shuffle(X_shadow[:, col])

            X_combined = np.hstack([X, X_shadow])

            if self._mode == "regression":
                model = xgb.XGBRegressor(
                    max_depth=self._max_depth,
                    n_estimators=self._n_estimators,
                    learning_rate=0.1,
                    random_state=self._random_state + iteration,
                    verbosity=0,
                )
            else:
                model = xgb.XGBClassifier(
                    max_depth=self._max_depth,
                    n_estimators=self._n_estimators,
                    learning_rate=0.1,
                    random_state=self._random_state + iteration,
                    verbosity=0,
                )

            fit_kwargs: dict[str, Any] = {"verbose": False}
            if sample_weight is not None:
                fit_kwargs["sample_weight"] = sample_weight
            model.fit(X_combined, y, **fit_kwargs)

            all_importance = model.feature_importances_
            real_importance = all_importance[:n_features]
            shadow_importance = all_importance[n_features:]
            shadow_max = (
                float(np.max(shadow_importance)) if len(shadow_importance) > 0 else 0.0
            )

            for j in range(n_features):
                if real_importance[j] > shadow_max:
                    hit_counts[j] += 1

            importance_accum += real_importance
            shadow_max_accum += shadow_max

        hit_fractions = hit_counts / self._n_iterations
        avg_importance = importance_accum / self._n_iterations
        avg_shadow_max = shadow_max_accum / self._n_iterations

        confirmed = [
            feature_names[j]
            for j in range(n_features)
            if hit_fractions[j] >= self._confirmation_threshold
        ]
        rejected = [
            feature_names[j]
            for j in range(n_features)
            if hit_fractions[j] < self._tentative_threshold
        ]
        tentative = [
            feature_names[j]
            for j in range(n_features)
            if self._tentative_threshold <= hit_fractions[j] < self._confirmation_threshold
        ]

        importance_scores = {
            feature_names[j]: float(avg_importance[j]) for j in range(n_features)
        }

        logger.info(
            "Boruta (gain-based, %s) complete: %d confirmed, %d rejected, %d tentative",
            self._mode,
            len(confirmed),
            len(rejected),
            len(tentative),
        )

        return BorutaResult(
            confirmed=confirmed,
            rejected=rejected,
            tentative=tentative,
            importance_scores=importance_scores,
            shadow_threshold=avg_shadow_max,
            n_iterations=self._n_iterations,
        )

