"""XGBoost 3.2+ multi-target vector leaf training utility.

Trains a single ``XGBRegressor`` with ``multi_strategy='multi_output_tree'``
for joint prediction of multiple targets (e.g. win_prob + spread + total).
Binary classification targets use sigmoid post-processing.

Designed for MLB/NHL which currently train 3 separate models; multi-target
trains one model with shared splits that capture cross-target correlations.

Reference: xgboost-3.2-multi-target-vector-leaf [infrastructure, P2].
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass
class MultiTargetConfig:
    """Configuration for multi-target training."""

    strategy: str = "multi_output_tree"  # or "one_output_per_tree"
    compare_strategies: bool = True
    primary_metric: str = "brier"
    primary_target_idx: int = 0


@dataclass
class MultiTargetResult:
    """Result of multi-target training."""

    model: Any  # xgb.XGBRegressor with multi-output
    strategy_used: str
    per_target_metrics: dict[str, dict[str, float]]
    comparison: dict[str, float] | None = None
    feature_importances: dict[str, float] = field(default_factory=dict)


class MultiTargetTrainer:
    """Train a single XGBoost model for multiple targets.

    Uses ``XGBRegressor`` with multi-output support (XGBoost >= 3.2).
    Binary classification targets get sigmoid post-processing.

    Parameters
    ----------
    config : MultiTargetConfig | None
        Training configuration.  ``None`` → sensible defaults.
    """

    def __init__(self, config: MultiTargetConfig | None = None) -> None:
        self.config = config or MultiTargetConfig()

    def train(
        self,
        X_train: pd.DataFrame | np.ndarray,
        y_train: pd.DataFrame,
        X_val: pd.DataFrame | np.ndarray,
        y_val: pd.DataFrame,
        *,
        xgb_params: dict[str, Any] | None = None,
        sample_weights: np.ndarray | None = None,
        target_types: dict[str, str] | None = None,
        early_stopping_rounds: int = 50,
    ) -> MultiTargetResult:
        """Train multi-target model.

        Parameters
        ----------
        X_train, X_val : features
        y_train, y_val : DataFrames with one column per target
        xgb_params : XGBoost hyperparameters (minus multi_strategy)
        sample_weights : optional per-sample weights
        target_types : mapping of column name → "classification" | "regression".
            If None, all targets are treated as regression.
        early_stopping_rounds : patience for early stopping

        Returns
        -------
        MultiTargetResult with trained model and per-target metrics.
        """
        import xgboost as xgb

        target_types = target_types or {}
        params = dict(xgb_params or {})
        cfg = self.config

        targets = list(y_train.columns)
        y_tr = y_train[targets].values
        y_va = y_val[targets].values

        if cfg.compare_strategies:
            results: dict[str, tuple[Any, dict[str, dict[str, float]]]] = {}
            for strat in ["multi_output_tree", "one_output_per_tree"]:
                model = self._fit_model(
                    xgb,
                    params,
                    strat,
                    X_train,
                    y_tr,
                    X_val,
                    y_va,
                    sample_weights,
                    early_stopping_rounds,
                )
                metrics = self.evaluate(model, X_val, y_val, target_types)
                results[strat] = (model, metrics)

            # Pick best by primary metric on primary target
            primary_target = targets[cfg.primary_target_idx]
            best_strat = min(
                results,
                key=lambda s: results[s][1].get(primary_target, {}).get(cfg.primary_metric, 999),
            )
            model, per_target_metrics = results[best_strat]

            comparison = {}
            for strat, (_, m) in results.items():
                val = m.get(primary_target, {}).get(cfg.primary_metric, float("nan"))
                comparison[strat] = val
        else:
            model = self._fit_model(
                xgb,
                params,
                cfg.strategy,
                X_train,
                y_tr,
                X_val,
                y_va,
                sample_weights,
                early_stopping_rounds,
            )
            per_target_metrics = self.evaluate(model, X_val, y_val, target_types)
            best_strat = cfg.strategy
            comparison = None

        # Feature importances (averaged across outputs)
        try:
            imp_raw = model.feature_importances_
            if isinstance(X_train, pd.DataFrame):
                names = list(X_train.columns)
            else:
                n_feats = imp_raw.shape[-1] if imp_raw.ndim > 1 else len(imp_raw)
                names = [f"f{i}" for i in range(n_feats)]
            if imp_raw.ndim == 2:
                avg_imp = imp_raw.mean(axis=0)
            else:
                avg_imp = imp_raw
            feature_importances = {name: float(val) for name, val in zip(names, avg_imp)}
        except Exception:
            feature_importances = {}

        return MultiTargetResult(
            model=model,
            strategy_used=best_strat,
            per_target_metrics=per_target_metrics,
            comparison=comparison,
            feature_importances=feature_importances,
        )

    def predict(
        self,
        model: Any,
        X: pd.DataFrame | np.ndarray,
        target_types: dict[str, str] | None = None,
        target_names: list[str] | None = None,
    ) -> dict[str, np.ndarray]:
        """Predict with post-processing for classification targets.

        Returns dict mapping target name → prediction array.
        """
        target_types = target_types or {}
        raw = model.predict(X)

        if raw.ndim == 1:
            raw = raw.reshape(-1, 1)

        n_targets = raw.shape[1]
        if target_names is None:
            target_names = [f"target_{i}" for i in range(n_targets)]

        result: dict[str, np.ndarray] = {}
        for i, name in enumerate(target_names):
            preds = raw[:, i]
            if target_types.get(name) == "classification":
                preds = self._sigmoid(preds)
            result[name] = preds

        return result

    def evaluate(
        self,
        model: Any,
        X_val: pd.DataFrame | np.ndarray,
        y_val: pd.DataFrame,
        target_types: dict[str, str] | None = None,
    ) -> dict[str, dict[str, float]]:
        """Evaluate model on validation set, computing per-target metrics."""
        target_types = target_types or {}
        targets = list(y_val.columns)
        preds = self.predict(model, X_val, target_types, targets)

        metrics: dict[str, dict[str, float]] = {}
        for name in targets:
            y_true = y_val[name].values
            y_pred = preds[name]
            target_metrics: dict[str, float] = {}

            if target_types.get(name) == "classification":
                # Brier score
                target_metrics["brier"] = float(np.mean((y_pred - y_true) ** 2))
                # Accuracy (threshold 0.5)
                target_metrics["accuracy"] = float(np.mean((y_pred >= 0.5).astype(int) == y_true))
            else:
                # MSE / RMSE / MAE
                target_metrics["mse"] = float(np.mean((y_pred - y_true) ** 2))
                target_metrics["rmse"] = math.sqrt(target_metrics["mse"])
                target_metrics["mae"] = float(np.mean(np.abs(y_pred - y_true)))

            metrics[name] = target_metrics

        return metrics

    @staticmethod
    def _sigmoid(z: np.ndarray) -> np.ndarray:
        """Numerically stable sigmoid."""
        return np.asarray(
            np.where(
                z >= 0,
                1.0 / (1.0 + np.exp(-z)),
                np.exp(z) / (1.0 + np.exp(z)),
            )
        )

    @staticmethod
    def _fit_model(
        xgb: Any,
        params: dict[str, Any],
        strategy: str,
        X_train: Any,
        y_train: np.ndarray,
        X_val: Any,
        y_val: np.ndarray,
        sample_weights: np.ndarray | None,
        early_stopping_rounds: int,
    ) -> Any:
        """Fit an XGBRegressor with the given multi_strategy."""
        model = xgb.XGBRegressor(
            **params,
            multi_strategy=strategy,
            early_stopping_rounds=early_stopping_rounds,
            random_state=42,
        )
        try:
            model.fit(
                X_train,
                y_train,
                eval_set=[(X_val, y_val)],
                sample_weight=sample_weights,
                verbose=False,
            )
        except Exception as e:
            logger.warning(
                "multi_target %s early stopping failed (%s), retrying without",
                strategy,
                e,
            )
            model.set_params(early_stopping_rounds=None)
            model.fit(
                X_train,
                y_train,
                sample_weight=sample_weights,
                verbose=False,
            )
        return model
