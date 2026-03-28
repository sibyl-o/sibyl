"""Trainer for the TimeGrad diffusion forecasting expert.

Constructs sliding-window sequences from the same sample DataFrame that
the XGBoost trainer produces, then trains the DiffusionForecaster with
MSE noise-prediction loss, Adam optimizer, and early stopping.

Follows the same pattern as ``WaveNetTrainer``, ``TFTTrainer``, etc.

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
    from sibyl.domains.crypto.diffusion_model import DiffusionForecaster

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


class DiffusionTrainer:
    """Train a :class:`DiffusionForecaster` on sequential crypto feature data.

    Example::

        trainer = DiffusionTrainer()
        model = trainer.train(
            df=samples_df,
            feature_cols=pruned_features,
            label_col="label",
            lookback=30,
        )
        model.save("models/crypto_v15/diffusion")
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
        hidden_dim: int = 64,
        n_gru_layers: int = 2,
        n_diffusion_steps: int = 100,
        n_inference_steps: int = 50,
        n_samples: int = 5,
        dropout: float = 0.1,
        random_state: int = 42,
        verbose: bool = True,
    ) -> DiffusionForecaster:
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
        n_epochs : int
            Maximum training epochs.
        patience : int
            Early stopping patience (epochs without validation improvement).
        batch_size : int
            Training batch size.
        lr : float
            Learning rate for Adam optimizer.
        val_frac : float
            Fraction of sequences reserved for validation (temporal split).
        hidden_dim : int
            GRU hidden state and denoising MLP width.
        n_gru_layers : int
            Number of stacked GRU layers.
        n_diffusion_steps : int
            T — number of forward diffusion steps.
        n_inference_steps : int
            DDIM accelerated reverse sampling steps.
        n_samples : int
            K — trajectories per prediction for probability estimation.
        dropout : float
            Dropout rate.
        random_state : int
            Random seed for reproducibility.
        verbose : bool
            Log training progress.

        Returns
        -------
        DiffusionForecaster
            Trained model with ``_fitted=True``.
        """
        from sibyl.domains.crypto.diffusion_model import DiffusionConfig, DiffusionForecaster

        if torch is None:
            raise ImportError("DiffusionTrainer requires torch. pip install 'sibyl[deep]'")

        torch.manual_seed(random_state)

        df_sorted = df.sort_values("as_of").reset_index(drop=True)

        with log_timing(logger, "sequence_build"):
            X_seq, y_seq = self._build_sequences(
                df_sorted,
                feature_cols,
                label_col,
                lookback,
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
            torch.from_numpy(X_seq[:n_train].astype(np.float32)),
            nan=0.0,
        )
        y_train = torch.from_numpy(y_seq[:n_train].astype(np.float32))
        X_val = torch.nan_to_num(
            torch.from_numpy(X_seq[n_train:].astype(np.float32)),
            nan=0.0,
        )
        y_val = torch.from_numpy(y_seq[n_train:].astype(np.float32))

        input_dim = len(feature_cols)
        config = DiffusionConfig(
            lookback=lookback,
            hidden_dim=hidden_dim,
            n_gru_layers=n_gru_layers,
            n_diffusion_steps=n_diffusion_steps,
            n_inference_steps=n_inference_steps,
            n_samples=n_samples,
            dropout=dropout,
            n_epochs=n_epochs,
            batch_size=batch_size,
            lr=lr,
        )
        model = DiffusionForecaster(input_dim=input_dim, config=config)

        # Move network to device with GPU probe
        if device.type in ("cuda", "mps"):
            try:
                model._net.to(device)
                with torch.no_grad():
                    model._net(X_train[:1].to(device), y_train[:1].to(device))
            except RuntimeError:
                logger.warning("GPU forward pass failed, falling back to CPU")
                device = torch.device("cpu")
                model._net.to(device)
        else:
            model._net.to(device)
        logger.info("Diffusion training on %s", device)

        X_train = X_train.to(device)
        y_train = y_train.to(device)
        X_val = X_val.to(device)
        y_val = y_val.to(device)

        train_ds = TensorDataset(X_train, y_train)
        train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)

        optimizer = torch.optim.Adam(model._net.parameters(), lr=lr)

        best_val_loss = float("inf")
        patience_counter = 0
        best_state = None
        final_epoch = 0

        with log_timing(logger, "diffusion_train_loop"):
            for epoch in range(n_epochs):
                model._net.train()
                train_loss = 0.0
                n_batches = 0
                for xb, yb in train_loader:
                    optimizer.zero_grad()
                    loss = model._net(xb, yb)
                    loss.backward()
                    optimizer.step()
                    train_loss += loss.item()
                    n_batches += 1

                avg_train_loss = train_loss / max(n_batches, 1)

                # Validation loss
                model._net.eval()
                with torch.no_grad():
                    val_loss = model._net(X_val, y_val).item()

                if val_loss < best_val_loss:
                    best_val_loss = val_loss
                    patience_counter = 0
                    best_state = {k: v.clone() for k, v in model._net.state_dict().items()}
                else:
                    patience_counter += 1

                final_epoch = epoch + 1

                if verbose and (epoch + 1) % 10 == 0:
                    logger.info(
                        "Diffusion epoch %d/%d: train_loss=%.4f, val_loss=%.4f",
                        epoch + 1,
                        n_epochs,
                        avg_train_loss,
                        val_loss,
                    )

                if patience_counter >= patience:
                    logger.info("Diffusion early stopping at epoch %d", epoch + 1)
                    break

            if best_state is not None:
                model._net.load_state_dict(best_state)

            model._fitted = True

        model._net.eval()
        model._net.to("cpu")

        logger.info(
            "Diffusion training complete: %d sequences, %d epochs, val_loss=%.4f",
            n_train,
            final_epoch,
            best_val_loss,
        )
        return model

    @staticmethod
    def _build_sequences(
        df: pd.DataFrame,
        feature_cols: list[str],
        label_col: str,
        lookback: int,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Build sliding-window sequences from a time-sorted DataFrame.

        Parameters
        ----------
        df : DataFrame
            Time-sorted data with feature columns and label column.
        feature_cols : list[str]
            Column names to use as features.
        label_col : str
            Column name for the target label.
        lookback : int
            Sequence length (number of timesteps per window).

        Returns
        -------
        tuple[np.ndarray, np.ndarray]
            X_seq of shape (N, lookback, n_features) and y of shape (N,).
        """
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
