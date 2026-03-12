"""Trainer for multi-task cross-domain model.

Loads feature matrices from multiple domains, aligns training windows,
and trains the shared backbone with per-domain mini-batches.

Usage::

    from sibyl.learning.multi_task_trainer import MultiTaskTrainer
    from sibyl.learning.multi_task import MultiTaskConfig

    trainer = MultiTaskTrainer()
    model, losses = trainer.train(
        domain_dfs={
            "crypto": (df_crypto, crypto_feature_cols),
            "nfl": (df_nfl, nfl_feature_cols),
        },
        config=MultiTaskConfig(shared_dim=64, n_epochs=20),
    )
    prob = model.predict("crypto", X_new)
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np
import pandas as pd

from sibyl.learning.multi_task import MultiTaskConfig, MultiTaskModel

logger = logging.getLogger(__name__)


class MultiTaskTrainer:
    """Train multi-task model from domain DataFrames.

    Each domain provides a DataFrame with features and a label column.
    The trainer extracts feature matrices, handles missing values via
    fillna(0), applies a temporal train/val split, and trains the
    :class:`MultiTaskModel`.

    Domains with fewer than ``min_samples`` rows after splitting are
    skipped with a warning.
    """

    def __init__(self, min_samples: int = 10) -> None:
        self._min_samples = min_samples

    @staticmethod
    def _extract_features(
        df: pd.DataFrame,
        feature_cols: list[str],
        label_col: str = "label",
    ) -> tuple[np.ndarray, np.ndarray]:
        """Extract (X, y) from DataFrame.

        Missing features are filled with 0 (XGBoost handles NaN natively
        but neural networks do not).

        Args:
            df: DataFrame containing features and label.
            feature_cols: Column names to use as features.
            label_col: Column name for binary label.

        Returns:
            (X, y) as float32 numpy arrays.
        """
        X = df[feature_cols].fillna(0).values.astype(np.float32)
        y = df[label_col].values.astype(np.float32)
        return X, y

    def train(
        self,
        domain_dfs: dict[str, tuple[pd.DataFrame, list[str]]],
        label_col: str = "label",
        config: MultiTaskConfig | None = None,
        val_frac: float = 0.2,
        verbose: bool = True,
    ) -> tuple[MultiTaskModel, dict[str, list[float]]]:
        """Train multi-task model from multiple domain DataFrames.

        Performs a temporal split (first ``1 - val_frac`` rows for training,
        rest reserved for validation). Training data is passed to
        :meth:`MultiTaskModel.fit`.

        Args:
            domain_dfs: ``{"domain": (df, feature_cols)}`` mapping.
            label_col: Label column name in each DataFrame.
            config: Model/training configuration. Defaults are used if None.
            val_frac: Fraction of each domain's data reserved for validation
                (taken from the end to respect temporal ordering).
            verbose: Forward to :meth:`MultiTaskModel.fit` for epoch logging.

        Returns:
            ``(model, loss_histories)`` tuple.

        Raises:
            ValueError: If no domain has enough data after splitting.
        """
        domain_data: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        domain_dims: dict[str, int] = {}
        val_data: dict[str, tuple[np.ndarray, np.ndarray]] = {}

        for domain, (df, feat_cols) in domain_dfs.items():
            X, y = self._extract_features(df, feat_cols, label_col)

            # Temporal split: first (1 - val_frac) for training
            split_idx = int(len(X) * (1 - val_frac))
            X_train, y_train = X[:split_idx], y[:split_idx]
            X_val, y_val = X[split_idx:], y[split_idx:]

            if len(X_train) < self._min_samples:
                logger.warning(
                    "Domain %s has too few training samples (%d < %d), skipping",
                    domain,
                    len(X_train),
                    self._min_samples,
                )
                continue

            domain_data[domain] = (X_train, y_train)
            domain_dims[domain] = X_train.shape[1]

            if len(X_val) > 0:
                val_data[domain] = (X_val, y_val)

            logger.info(
                "Domain %s: %d train / %d val samples, %d features",
                domain,
                len(X_train),
                len(X_val),
                X_train.shape[1],
            )

        if not domain_data:
            raise ValueError("No domains with sufficient data for training")

        # Create and train model
        model = MultiTaskModel(domain_dims, config)
        losses = model.fit(domain_data, verbose=verbose)

        # Log validation metrics if available
        if val_data and model.is_fitted:
            for domain, (X_val, y_val) in val_data.items():
                if domain in domain_dims:
                    preds = model.predict(domain, X_val)
                    acc = float(np.mean((preds > 0.5).astype(float) == y_val))
                    logger.info("Domain %s val accuracy: %.4f", domain, acc)

        return model, losses

    def train_from_arrays(
        self,
        domain_arrays: dict[str, tuple[np.ndarray, np.ndarray]],
        config: MultiTaskConfig | None = None,
        verbose: bool = True,
    ) -> tuple[MultiTaskModel, dict[str, list[float]]]:
        """Train directly from numpy arrays (skip DataFrame extraction).

        Convenience method when feature extraction is already done.

        Args:
            domain_arrays: ``{"domain": (X, y)}`` with X as (N, F) and
                y as (N,) float32 arrays.
            config: Model/training configuration.
            verbose: Forward to fit() for epoch logging.

        Returns:
            ``(model, loss_histories)`` tuple.
        """
        domain_dims = {d: X.shape[1] for d, (X, _) in domain_arrays.items()}

        model = MultiTaskModel(domain_dims, config)
        losses = model.fit(domain_arrays, verbose=verbose)

        return model, losses
