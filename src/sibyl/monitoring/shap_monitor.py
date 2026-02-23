"""SHAP-based feature drift monitoring.

Tracks SHAP value distributions over time windows and detects when a
feature's contribution to predictions has shifted via KS test.

Unlike raw feature distribution monitoring (PCA/autoencoder), SHAP drift
detects changes in how the MODEL USES features — more actionable.

Dependency: ``shap`` (optional, in ``sibyl[crypto-ml]`` extras).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from scipy.stats import ks_2samp

logger = logging.getLogger(__name__)


@dataclass
class SHAPFeatureDrift:
    """Drift details for a single feature."""

    feature_name: str
    ks_statistic: float
    p_value: float
    mean_shift: float


@dataclass
class SHAPDriftResult:
    """Result of SHAP drift check across all features."""

    drifted_features: list[str]
    feature_details: dict[str, SHAPFeatureDrift]
    n_features: int
    alpha: float

    @property
    def has_drift(self) -> bool:
        return len(self.drifted_features) > 0

    @property
    def n_drifted(self) -> int:
        return len(self.drifted_features)


class SHAPMonitor:
    """Monitors SHAP value distributions for feature drift.

    Stores a reference window of SHAP values (from training) and
    compares against current SHAP values using per-feature KS tests.
    """

    def __init__(
        self,
        reference_shap: np.ndarray,
        feature_names: list[str],
    ) -> None:
        self.reference_shap = reference_shap
        self.feature_names = feature_names

    @classmethod
    def from_model(
        cls,
        model: Any,
        X_reference: np.ndarray,
        feature_names: list[str],
    ) -> SHAPMonitor:
        """Create monitor by computing SHAP values from a model.

        For XGBoost models, uses the native ``pred_contribs`` API (fast,
        avoids shap/xgboost version incompatibilities).  Falls back to
        ``shap.TreeExplainer`` for other tree-based models.
        """
        shap_values = cls._compute_shap_values(model, X_reference)
        return cls(reference_shap=np.asarray(shap_values), feature_names=feature_names)

    @staticmethod
    def _compute_shap_values(model: Any, X: np.ndarray) -> np.ndarray:
        """Extract SHAP values, preferring XGBoost native API."""
        # XGBoost sklearn wrappers expose get_booster()
        booster = getattr(model, "get_booster", None)
        if booster is not None:
            import xgboost as xgb

            dm = xgb.DMatrix(X)
            contribs = booster().predict(dm, pred_contribs=True)
            # Last column is the bias term — strip it
            result: np.ndarray = contribs[:, :-1]
            return result

        # Fallback: shap library for other tree models (LightGBM, CatBoost, etc.)
        import shap

        explainer = shap.TreeExplainer(model)
        sv = explainer.shap_values(X)
        if isinstance(sv, list):
            sv = sv[1]
        return np.asarray(sv)

    def check_drift(
        self,
        current_shap: np.ndarray,
        alpha: float = 0.01,
    ) -> SHAPDriftResult:
        """Compare current SHAP distributions against reference.

        No multiple testing correction is applied. With many features,
        consider using a lower alpha (e.g., alpha/n_features for Bonferroni)
        or treating n_drifted/n_features > threshold as the drift signal.

        Args:
            current_shap: SHAP values for recent predictions (n_samples, n_features).
            alpha: Significance level for per-feature KS test.

        Returns:
            SHAPDriftResult with drifted features and per-feature details.
        """
        if current_shap.shape[1] != len(self.feature_names):
            raise ValueError(
                f"Expected {len(self.feature_names)} features, "
                f"got {current_shap.shape[1]}"
            )

        drifted: list[str] = []
        details: dict[str, SHAPFeatureDrift] = {}

        for j, name in enumerate(self.feature_names):
            ref_col = self.reference_shap[:, j]
            cur_col = current_shap[:, j]
            stat, p_value = ks_2samp(ref_col, cur_col)
            mean_shift = float(np.mean(cur_col) - np.mean(ref_col))

            if p_value < alpha:
                drifted.append(name)
                details[name] = SHAPFeatureDrift(
                    feature_name=name,
                    ks_statistic=float(stat),
                    p_value=float(p_value),
                    mean_shift=mean_shift,
                )

        if drifted:
            logger.warning(
                "SHAP drift detected in %d/%d features: %s",
                len(drifted),
                len(self.feature_names),
                ", ".join(f"{d} (p={details[d].p_value:.4f})" for d in drifted),
            )

        return SHAPDriftResult(
            drifted_features=drifted,
            feature_details=details,
            n_features=len(self.feature_names),
            alpha=alpha,
        )

    def save_reference(self, path: Path | str) -> None:
        """Save reference SHAP values and feature names to .npz."""
        np.savez(
            str(path),
            shap_values=self.reference_shap,
            feature_names=np.array(self.feature_names),
        )

    @classmethod
    def load_reference(cls, path: Path | str) -> SHAPMonitor:
        """Load reference SHAP values from .npz file."""
        data = np.load(str(path), allow_pickle=False)
        return cls(
            reference_shap=data["shap_values"],
            feature_names=list(data["feature_names"]),
        )
