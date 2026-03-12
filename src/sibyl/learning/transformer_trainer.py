"""Trainer for Transformer-XL expert.

Builds sliding-window sequences from DataFrame, temporal train/val split.
Follows the same pattern as ``WaveNetTrainer`` / ``KANTrainer``.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from sibyl.learning.device import get_device
from sibyl.log_config import log_timing

if TYPE_CHECKING:
    from sibyl.learning.transformer_expert import TransformerXLExpert

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
    from torch.utils.data import DataLoader, TensorDataset
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    DataLoader = None  # type: ignore[assignment,misc]
    TensorDataset = None  # type: ignore[assignment,misc]


class TransformerXLTrainer:
    """Train a :class:`TransformerXLExpert` on sequential feature data.

    Example::

        trainer = TransformerXLTrainer()
        expert = trainer.train(
            df=samples_df,
            feature_cols=pruned_features,
            label_col="label",
            lookback=30,
        )
        expert.save("models/crypto_v15/transformer_xl")
    """

    def train(
        self,
        df: pd.DataFrame,
        feature_cols: list[str],
        label_col: str = "label",
        lookback: int = 30,
        n_epochs: int = 50,
        patience: int = 5,
        batch_size: int = 32,
        lr: float = 1e-3,
        val_frac: float = 0.2,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        d_ff: int = 128,
        memory_length: int = 30,
        dropout: float = 0.1,
        random_state: int = 42,
        verbose: bool = True,
    ) -> TransformerXLExpert:
        """Train from a time-sorted DataFrame of extracted features.

        Parameters
        ----------
        df : DataFrame
            Must contain ``as_of`` (timestamp), ``label_col``, and all
            columns in ``feature_cols``.
        feature_cols : list[str]
            Feature column names (determines ``input_dim``).
        lookback : int
            Number of consecutive bars per sequence.
        val_frac : float
            Fraction of sequences reserved for validation (temporal split).

        Returns
        -------
        TransformerXLExpert
            Trained expert with ``_fitted=True``.
        """
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            TransformerXLExpert,
        )

        if torch is None:
            raise ImportError(
                "TransformerXLTrainer requires torch. pip install 'sibyl[deep]'"
            )

        torch.manual_seed(random_state)

        df_sorted = df.sort_values("as_of").reset_index(drop=True)

        with log_timing(logger, "sequence_build"):
            X_seq, y_seq = self._build_sequences(
                df_sorted, feature_cols, label_col, lookback,
            )

        if len(X_seq) < 10:
            raise ValueError(
                f"Only {len(X_seq)} sequences (need >= 10). "
                f"Need at least {lookback + 10} samples sorted by time."
            )

        n_val = max(1, int(len(X_seq) * val_frac))
        n_train = len(X_seq) - n_val

        device = get_device()

        X_train = torch.nan_to_num(
            torch.from_numpy(X_seq[:n_train].astype(np.float32)), nan=0.0,
        )
        y_train = torch.from_numpy(y_seq[:n_train].astype(np.float32))
        X_val = torch.nan_to_num(
            torch.from_numpy(X_seq[n_train:].astype(np.float32)), nan=0.0,
        )
        y_val = torch.from_numpy(y_seq[n_train:].astype(np.float32))

        input_dim = len(feature_cols)
        config = TransformerXLConfig(
            lookback=lookback,
            d_model=d_model,
            n_heads=n_heads,
            n_layers=n_layers,
            d_ff=d_ff,
            memory_length=memory_length,
            dropout=dropout,
            n_epochs=n_epochs,
            batch_size=batch_size,
            lr=lr,
        )
        expert = TransformerXLExpert(input_dim=input_dim, config=config)

        if device.type == "cuda":
            try:
                expert._net.to(device)
                with torch.no_grad():
                    expert._net(X_train[:1].to(device))
            except RuntimeError:
                logger.warning("GPU forward pass failed, falling back to CPU")
                device = torch.device("cpu")
                expert._net.to(device)
        logger.info("TransformerXL training on %s", device)

        X_train = X_train.to(device)
        y_train = y_train.to(device)
        X_val = X_val.to(device)
        y_val = y_val.to(device)

        train_ds = TensorDataset(X_train, y_train)
        train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)

        optimizer = torch.optim.Adam(expert._net.parameters(), lr=lr)
        criterion = nn.BCELoss()

        best_val_loss = float("inf")
        patience_counter = 0
        best_state = None
        final_epoch = 0

        with log_timing(logger, "transformer_xl_train_loop"):
            for epoch in range(n_epochs):
                expert._net.train()
                train_loss = 0.0
                n_batches = 0
                for xb, yb in train_loader:
                    optimizer.zero_grad()
                    pred, _ = expert._net(xb)
                    loss = criterion(pred.squeeze(-1), yb)
                    loss.backward()
                    optimizer.step()
                    train_loss += loss.item()
                    n_batches += 1

                avg_train_loss = train_loss / max(n_batches, 1)

                expert._net.eval()
                with torch.no_grad():
                    val_pred, _ = expert._net(X_val)
                    val_loss = criterion(val_pred.squeeze(-1), y_val).item()

                if val_loss < best_val_loss:
                    best_val_loss = val_loss
                    patience_counter = 0
                    best_state = {
                        k: v.clone()
                        for k, v in expert._net.state_dict().items()
                    }
                else:
                    patience_counter += 1

                final_epoch = epoch + 1

                if verbose and (epoch + 1) % 10 == 0:
                    logger.info(
                        "TransformerXL epoch %d/%d: train_loss=%.4f, val_loss=%.4f",
                        epoch + 1,
                        n_epochs,
                        avg_train_loss,
                        val_loss,
                    )

                if patience_counter >= patience:
                    logger.info(
                        "TransformerXL early stopping at epoch %d", epoch + 1
                    )
                    break

            if best_state is not None:
                expert._net.load_state_dict(best_state)

            expert._fitted = True

        expert._net.eval()
        with torch.no_grad():
            val_probs, _ = expert._net(X_val)
            val_probs = val_probs.squeeze(-1).cpu().numpy()
            val_preds_int = (val_probs > 0.5).astype(int)
            val_acc = float(np.mean(val_preds_int == y_seq[n_train:]))
        expert._net.to("cpu")

        logger.info(
            "TransformerXL training complete: %d sequences, %d epochs, "
            "val_loss=%.4f, val_acc=%.3f",
            n_train,
            final_epoch,
            best_val_loss,
            val_acc,
        )
        return expert

    @staticmethod
    def _build_sequences(
        df: pd.DataFrame,
        feature_cols: list[str],
        label_col: str,
        lookback: int,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Build sliding-window sequences from a time-sorted DataFrame."""
        features = df[feature_cols].values
        labels = df[label_col].values

        n = len(df)
        if n < lookback:
            return np.empty((0, lookback, len(feature_cols))), np.empty((0,))

        sequences = []
        seq_labels = []
        for i in range(lookback, n):
            seq = features[i - lookback : i]
            sequences.append(seq)
            seq_labels.append(labels[i])

        return (
            np.array(sequences, dtype=np.float32),
            np.array(seq_labels, dtype=np.float32),
        )
