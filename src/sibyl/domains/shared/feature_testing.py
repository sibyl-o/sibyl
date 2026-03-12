"""Target Permutation Test for feature importance significance.

Trains the model on permuted targets to build a null distribution of
"random" importances per feature. Features whose real importance does
not significantly exceed the null are provably noise.

Reference: Target Permutation Test (Electronics, 2025).
Complements BorutaSHAPSelector — simpler, faster, no SHAP dependency.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import xgboost as xgb

logger = logging.getLogger(__name__)


@dataclass
class PermutationResult:
    """Result of target permutation feature test."""

    p_values: dict[str, float]
    real_importances: dict[str, float]
    n_permutations: int
    significance_level: float = 0.05

    @property
    def significant(self) -> list[str]:
        """Features with p < significance_level (keep these)."""
        return [f for f, p in self.p_values.items() if p < self.significance_level]

    @property
    def insignificant(self) -> list[str]:
        """Features with p >= significance_level (noise candidates)."""
        return [f for f, p in self.p_values.items() if p >= self.significance_level]


def target_permutation_test(
    X: np.ndarray,
    y: np.ndarray,
    feature_names: list[str],
    *,
    n_permutations: int = 20,
    significance_level: float = 0.05,
    sample_weight: np.ndarray | None = None,
    random_state: int = 42,
    mode: str = "classification",
) -> PermutationResult:
    """Run target permutation test on all features.

    For each permutation: shuffle y, train XGBoost, record importances.
    P-value per feature = fraction of null importances >= real importance.

    Args:
        X: Feature matrix (n_samples, n_features).
        y: Target array (binary for classification, continuous for regression).
        feature_names: Column names matching X columns.
        n_permutations: Number of permuted-target fits (20 -> p_min=0.05).
        significance_level: Threshold for significant/insignificant split.
        sample_weight: Optional sample weights for training.
        random_state: RNG seed for reproducibility.

    Returns:
        PermutationResult with p-values and importances.
    """
    if len(feature_names) == 0 or X.size == 0:
        raise ValueError("X and features must be non-empty")

    if len(feature_names) != X.shape[1]:
        raise ValueError(f"feature_names length ({len(feature_names)}) != X columns ({X.shape[1]})")

    rng = np.random.RandomState(random_state)
    n_features = X.shape[1]

    use_regressor = mode == "regression"
    params = {
        "n_estimators": 100,
        "max_depth": 4,
        "learning_rate": 0.1,
        "eval_metric": "rmse" if use_regressor else "logloss",
        "verbosity": 0,
        "random_state": random_state,
        "n_jobs": 1,
    }
    model_cls = xgb.XGBRegressor if use_regressor else xgb.XGBClassifier
    real_model = model_cls(**params)
    real_model.fit(X, y, sample_weight=sample_weight)
    real_importance = real_model.feature_importances_

    null_importances = np.zeros((n_permutations, n_features))
    for i in range(n_permutations):
        y_perm = rng.permutation(y)
        null_model = model_cls(**{**params, "random_state": random_state + i + 1})
        null_model.fit(X, y_perm, sample_weight=sample_weight)
        null_importances[i] = null_model.feature_importances_

    p_values = {}
    real_imp_dict = {}
    for j, name in enumerate(feature_names):
        p_values[name] = float(np.mean(null_importances[:, j] >= real_importance[j]))
        real_imp_dict[name] = float(real_importance[j])

    n_sig = sum(1 for p in p_values.values() if p < significance_level)
    logger.info(
        "Target permutation: %d/%d features significant (p < %.2f) from %d permutations",
        n_sig,
        n_features,
        significance_level,
        n_permutations,
    )

    return PermutationResult(
        p_values=p_values,
        real_importances=real_imp_dict,
        n_permutations=n_permutations,
        significance_level=significance_level,
    )
