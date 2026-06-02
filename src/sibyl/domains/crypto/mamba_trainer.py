"""Trainer for the Mamba SSM crypto expert.

Constructs sliding-window sequences from the same sample DataFrame that the
XGBoost trainer produces, then trains the Mamba network with BCELoss,
Adam optimizer, and early stopping.

Follows the same pattern as ``ITransformerTrainer`` — reuses ``_build_sequences()``
for temporal-split train/val.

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
    from sibyl.domains.crypto.mamba_model import MambaCryptoModel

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


class MambaTrainer:
    """Train a :class:`MambaCryptoModel` on sequential crypto feature data.

    Example::

        trainer = MambaTrainer()
        model = trainer.train(
            df=samples_df,
            feature_cols=pruned_features,
            label_col="label",
            lookback=30,
        )
        model.save("models/crypto_v12/mamba")
    """

    def train(
        self,
        df: pd.DataFrame,
        feature_cols: list[str],
        label_col: str = "label",
        lookback: int = 30,
        n_epochs: int = 50,
        patience: int = 5,
        batch_size: int = 64,
        lr: float = 1e-3,
        val_frac: float = 0.2,
        d_model: int = 64,
        d_inner: int = 128,
        d_state: int = 16,
        n_layers: int = 4,
        conv_kernel: int = 4,
        dropout: float = 0.1,
        random_state: int = 42,
    ) -> MambaCryptoModel:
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
        MambaCryptoModel
            Trained model with ``is_fitted=True``.
        """
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        if torch is None:
            raise ImportError("MambaTrainer requires torch. pip install 'sibyl[deep]'")

        torch.manual_seed(random_state)

        # Sort by time — critical for temporal integrity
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

        # Temporal split: last val_frac of sequences for validation
        n_val = max(1, int(len(X_seq) * val_frac))
        n_train = len(X_seq) - n_val

        device = get_device()

        # Fit per-feature z-score stats on the TRAIN split only, then apply to
        # both splits. Unnormalized inputs saturate the Mamba SSM scan → output
        # pins at 0 (the 2026-06-02 bug). Stats persist with the model so
        # inference standardizes identically (no train/serve skew). Normalize
        # BEFORE nan_to_num so missing values become the feature mean (0 after
        # centering), not a raw 0 far from the typical value.
        from sibyl.learning.sequence_expert import SequenceNormalizer

        X_train_raw = X_seq[:n_train].astype(np.float32)
        normalizer = SequenceNormalizer.fit(X_train_raw)

        X_train = torch.nan_to_num(
            torch.from_numpy(normalizer.transform(X_train_raw)),
            nan=0.0,
        )
        y_train = torch.from_numpy(y_seq[:n_train].astype(np.float32))
        X_val = torch.nan_to_num(
            torch.from_numpy(normalizer.transform(X_seq[n_train:].astype(np.float32))),
            nan=0.0,
        )
        y_val = torch.from_numpy(y_seq[n_train:].astype(np.float32))

        input_dim = len(feature_cols)
        model = MambaCryptoModel(
            input_dim=input_dim,
            lookback=lookback,
            d_model=d_model,
            d_inner=d_inner,
            d_state=d_state,
            n_layers=n_layers,
            conv_kernel=conv_kernel,
            dropout=dropout,
        )
        model._normalizer = normalizer

        if device.type in ("cuda", "mps"):
            try:
                model._net.to(device)
                with torch.no_grad():
                    model._net(X_train[:1].to(device))
            except RuntimeError:
                logger.warning("GPU forward pass failed, falling back to CPU")
                device = torch.device("cpu")
                model._net.to(device)
        logger.info("Mamba training on %s", device)

        X_train = X_train.to(device)
        y_train = y_train.to(device)
        X_val = X_val.to(device)
        y_val = y_val.to(device)

        train_ds = TensorDataset(X_train, y_train)
        train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)

        optimizer = torch.optim.Adam(model._net.parameters(), lr=lr)
        criterion = nn.BCELoss()

        best_val_loss = float("inf")
        patience_counter = 0
        best_state = None
        final_epoch = 0

        with log_timing(logger, "mamba_train_loop"):
            for epoch in range(n_epochs):
                model._net.train()
                train_loss = 0.0
                n_batches = 0
                for xb, yb in train_loader:
                    optimizer.zero_grad()
                    pred = model._net(xb).squeeze(-1)
                    loss = criterion(pred, yb)
                    loss.backward()
                    optimizer.step()
                    train_loss += loss.item()
                    n_batches += 1

                avg_train_loss = train_loss / max(n_batches, 1)

                model._net.eval()
                with torch.no_grad():
                    val_pred = model._net(X_val).squeeze(-1)
                    val_loss = criterion(val_pred, y_val).item()

                if val_loss < best_val_loss:
                    best_val_loss = val_loss
                    patience_counter = 0
                    best_state = {k: v.clone() for k, v in model._net.state_dict().items()}
                else:
                    patience_counter += 1

                final_epoch = epoch + 1

                if (epoch + 1) % 10 == 0:
                    logger.info(
                        "Mamba epoch %d/%d: train_loss=%.4f, val_loss=%.4f",
                        epoch + 1,
                        n_epochs,
                        avg_train_loss,
                        val_loss,
                    )

                if patience_counter >= patience:
                    logger.info("Mamba early stopping at epoch %d", epoch + 1)
                    break

            if best_state is not None:
                model._net.load_state_dict(best_state)

            model._fitted = True

        # Validation accuracy for logging
        model._net.eval()
        with torch.no_grad():
            val_probs = model._net(X_val).squeeze(-1).cpu().numpy()
            val_preds_int = (val_probs > 0.5).astype(int)
            val_acc = float(np.mean(val_preds_int == y_seq[n_train:]))
        model._net.to("cpu")

        logger.info(
            "Mamba training complete: %d sequences, %d epochs, val_loss=%.4f, val_acc=%.3f",
            n_train,
            final_epoch,
            best_val_loss,
            val_acc,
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

        Identical to ``ITransformerTrainer._build_sequences``.
        """
        features = df[feature_cols].values  # (N, F)
        labels = df[label_col].values  # (N,)

        n = len(df)
        if n < lookback:
            return np.empty((0, lookback, len(feature_cols))), np.empty((0,))

        sequences = []
        seq_labels = []
        for i in range(lookback, n):
            seq = features[i - lookback : i]  # (lookback, F)
            sequences.append(seq)
            seq_labels.append(labels[i])

        return (
            np.array(sequences, dtype=np.float32),
            np.array(seq_labels, dtype=np.float32),
        )
