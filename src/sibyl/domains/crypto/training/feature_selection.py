"""Feature selection helpers for crypto model training.

Extracted from CryptoModelTrainer to reduce trainer.py size.
Orchestrates Boruta, Consensus, RFE stability, target permutation,
and permutation importance feature selection methods.
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np
import pandas as pd

from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)


def run_feature_selection(
    X_train: np.ndarray,
    y_train: np.ndarray,
    feature_cols: list[str],
    weights: np.ndarray,
    model: Any,
    X_val_cal_prune: np.ndarray,
    val_cal_prune_df: pd.DataFrame,
    *,
    use_boruta: bool = False,
    use_target_permutation: bool = False,
    use_rfe_stability: bool = False,
    use_consensus: bool = False,
    use_permutation: bool = False,
    use_regressor: bool = False,
    target_mode: str = "outcome",
    min_feature_importance: float = 0.005,
    importance: dict[str, float] | None = None,
) -> tuple[list[str], float]:
    """Run feature selection pipeline and return pruned feature list.

    Returns:
        Tuple of (pruned_features, min_feature_importance).
        min_feature_importance is set to 0 when a selection method was used.
    """
    pruned_features = list(feature_cols)

    # Boruta-SHAP feature selection
    if use_boruta:
        pruned_features, min_feature_importance = _run_boruta(
            X_train, y_train, feature_cols, weights, pruned_features, min_feature_importance
        )

    # Target permutation test
    if use_target_permutation:
        pruned_features = _run_target_permutation(
            X_train, y_train, feature_cols, weights, pruned_features, use_regressor
        )

    # RFE stability selection
    if use_rfe_stability:
        pruned_features, min_feature_importance = _run_rfe_stability(
            X_train, y_train, feature_cols, weights, pruned_features, min_feature_importance
        )

    # Consensus feature selection
    if use_consensus:
        pruned_features, min_feature_importance = _run_consensus(
            X_train,
            y_train,
            feature_cols,
            weights,
            pruned_features,
            min_feature_importance,
            use_regressor,
        )

    # Permutation importance selection
    if use_permutation:
        pruned_features, min_feature_importance = _run_permutation_importance(
            model,
            feature_cols,
            X_val_cal_prune,
            val_cal_prune_df,
            pruned_features,
            min_feature_importance,
            target_mode,
        )

    # Threshold-based pruning (fallback)
    if min_feature_importance > 0 and importance is not None:
        pruned_features = [
            f for f in feature_cols if importance.get(f, 0) >= min_feature_importance
        ]

    return pruned_features, min_feature_importance


def _run_boruta(
    X_train: np.ndarray,
    y_train: np.ndarray,
    feature_cols: list[str],
    weights: np.ndarray,
    pruned_features: list[str],
    min_feature_importance: float,
) -> tuple[list[str], float]:
    """Run BorutaSHAP feature selection."""
    with log_timing(logger, "boruta_selection"):
        try:
            from sibyl.learning.boruta_shap import BorutaSHAPSelector

            boruta = BorutaSHAPSelector()
            boruta_result = boruta.run(
                X_train,
                y_train,
                feature_cols,
                sample_weight=weights,
            )
            if len(boruta_result.selected) >= 5:
                pruned_features = boruta_result.selected
                logger.info(
                    "Boruta selected %d/%d features (confirmed %d, tentative %d, rejected %d)",
                    len(boruta_result.selected),
                    len(feature_cols),
                    len(boruta_result.confirmed),
                    len(boruta_result.tentative),
                    len(boruta_result.rejected),
                )
                # Skip threshold pruning -- Boruta did the selection
                min_feature_importance = 0
            else:
                logger.warning(
                    "Boruta selected only %d features, falling back to threshold pruning",
                    len(boruta_result.selected),
                )
        except ImportError:
            logger.info("shap not installed, falling back to threshold pruning")
        except Exception:
            logger.warning(
                "Boruta selection failed, falling back to threshold pruning",
                exc_info=True,
            )
    return pruned_features, min_feature_importance


def _run_target_permutation(
    X_train: np.ndarray,
    y_train: np.ndarray,
    feature_cols: list[str],
    weights: np.ndarray,
    pruned_features: list[str],
    use_regressor: bool,
) -> list[str]:
    """Run target permutation test."""
    with log_timing(logger, "target_permutation"):
        try:
            from sibyl.domains.shared.feature_testing import target_permutation_test

            perm_mode = "regression" if use_regressor else "classification"
            perm_result = target_permutation_test(
                X_train,
                y_train,
                feature_cols,
                n_permutations=20,
                sample_weight=weights,
                mode=perm_mode,
            )
            sig_features = perm_result.significant
            if len(sig_features) >= 5:
                pruned_features = [f for f in pruned_features if f in sig_features]
                logger.info(
                    "Target permutation kept %d/%d features (p < %.2f)",
                    len(pruned_features),
                    len(feature_cols),
                    perm_result.significance_level,
                )
        except Exception:
            logger.warning("Target permutation test failed, skipping", exc_info=True)
    return pruned_features


def _run_rfe_stability(
    X_train: np.ndarray,
    y_train: np.ndarray,
    feature_cols: list[str],
    weights: np.ndarray,
    pruned_features: list[str],
    min_feature_importance: float,
) -> tuple[list[str], float]:
    """Run RFE stability selection."""
    with log_timing(logger, "rfe_stability"):
        try:
            from sibyl.learning.rfe_stability import RFEStabilitySelector

            rfe = RFEStabilitySelector()
            rfe_result = rfe.run(X_train, y_train, feature_cols, sample_weight=weights)
            if len(rfe_result.selected) >= 5:
                pruned_features = rfe_result.selected
                min_feature_importance = 0
                logger.info(
                    "RFE stability kept %d/%d features (threshold=%.2f)",
                    len(pruned_features),
                    len(feature_cols),
                    rfe_result.threshold,
                )
        except Exception:
            logger.warning("RFE stability selection failed, skipping", exc_info=True)
    return pruned_features, min_feature_importance


def _run_consensus(
    X_train: np.ndarray,
    y_train: np.ndarray,
    feature_cols: list[str],
    weights: np.ndarray,
    pruned_features: list[str],
    min_feature_importance: float,
    use_regressor: bool,
) -> tuple[list[str], float]:
    """Run consensus feature selection."""
    with log_timing(logger, "consensus_selection"):
        try:
            from sibyl.learning.consensus_selector import ConsensusFeatureSelector

            consensus_mode = "regression" if use_regressor else "classification"
            consensus = ConsensusFeatureSelector(
                n_models=10,
                threshold=0.7,
                rank_cutoff_pct=0.5,
                mode=consensus_mode,
            )
            consensus_result = consensus.run(
                X_train,
                y_train,
                feature_cols,
                sample_weight=weights,
            )
            if len(consensus_result.selected) >= 5:
                pruned_features = consensus_result.selected
                min_feature_importance = 0
                logger.info(
                    "Consensus selected %d/%d features (threshold=%.2f)",
                    len(pruned_features),
                    len(feature_cols),
                    consensus_result.threshold,
                )
            else:
                logger.warning(
                    "Consensus selected only %d features, falling back to threshold",
                    len(consensus_result.selected),
                )
        except Exception:
            logger.warning("Consensus selection failed, skipping", exc_info=True)
    return pruned_features, min_feature_importance


def _run_permutation_importance(
    model: Any,
    feature_cols: list[str],
    X_val_cal_prune: np.ndarray,
    val_cal_prune_df: pd.DataFrame,
    pruned_features: list[str],
    min_feature_importance: float,
    target_mode: str,
) -> tuple[list[str], float]:
    """Run permutation importance selection."""
    with log_timing(logger, "permutation_selection"):
        try:
            from sibyl.learning.permutation_importance_selector import (
                PermutationImportanceSelector,
            )

            perm_selector = PermutationImportanceSelector(
                metric="brier", n_repeats=5, threshold=0.0
            )
            perm_X = pd.DataFrame(X_val_cal_prune, columns=feature_cols)
            # Use the same target transform as training.
            if target_mode == "edge_class" and "bs_prob" in val_cal_prune_df.columns:
                _bs_perm = val_cal_prune_df["bs_prob"].values
                _res_perm = val_cal_prune_df["label"].values.astype(np.float64) - _bs_perm
                perm_y = (np.abs(_res_perm) > 0.15).astype(np.int32)
            elif target_mode == "edge_residual" and "bs_prob" in val_cal_prune_df.columns:
                _bs_perm = val_cal_prune_df["bs_prob"].values
                perm_y = val_cal_prune_df["label"].values.astype(np.float64) - _bs_perm
            else:
                perm_y = val_cal_prune_df["label"].values
            perm_selected = perm_selector.select(model, perm_X, perm_y)
            if len(perm_selected) >= 5:
                pruned_features = [f for f in pruned_features if f in perm_selected]
                min_feature_importance = 0
                logger.info(
                    "Permutation importance kept %d/%d features",
                    len(pruned_features),
                    len(feature_cols),
                )
            else:
                logger.warning(
                    "Permutation selected only %d features, falling back",
                    len(perm_selected),
                )
        except Exception:
            logger.warning(
                "Permutation importance selection failed, skipping",
                exc_info=True,
            )
    return pruned_features, min_feature_importance
