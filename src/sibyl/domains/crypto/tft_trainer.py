"""Trainer for the Temporal Fusion Transformer crypto model.

Constructs sliding-window sequences from the same parquet data XGBoost uses,
handles padding, masking, and temporal train/val splits.

V2 additions: GRN variable selection, multi-horizon heads, quantile regression
(Lim et al. 2021).  All V2 features are opt-in.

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
    from sibyl.domains.crypto.tft_model import TFTCryptoModel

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


def _quantile_loss(
    pred_quantiles: torch.Tensor,
    target: torch.Tensor,
    quantiles: tuple[float, ...] = (0.1, 0.5, 0.9),
) -> torch.Tensor:
    """Pinball loss for quantile regression.

    Args:
        pred_quantiles: (B, Q) predicted quantile values.
        target: (B,) ground-truth values.
        quantiles: quantile levels corresponding to each column of pred_quantiles.

    Returns:
        Scalar mean pinball loss.
    """
    losses = []
    for i, q in enumerate(quantiles):
        errors = target - pred_quantiles[:, i]
        losses.append(torch.max(q * errors, (q - 1) * errors).mean())
    return sum(losses) / len(losses)  # type: ignore[return-value]


class TFTTrainer:
    """Train a TFT model on sequential crypto data.

    Constructs sliding windows from the sample DataFrame that the XGBoost
    trainer produces.  Each window of ``lookback`` consecutive rows (sorted
    by ``as_of``) becomes one sequence sample.  The label for the sequence
    is the label of the *last* row in the window.

    Example::

        trainer = TFTTrainer()
        model = trainer.train(
            df=samples_df,
            feature_cols=["ret_1d", "vol_7d", ...],
            label_col="label",
            lookback=30,
        )
        model.save("models/crypto_v8/tft")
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
        hidden_dim: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dropout: float = 0.1,
        random_state: int = 42,
        *,
        use_variable_selection: bool = False,
        multi_horizon: bool = False,
        use_quantiles: bool = False,
        horizon_loss_weight: float = 0.3,
        quantile_loss_weight: float = 0.2,
    ) -> TFTCryptoModel:
        """Train TFT model on sequential crypto data.

        Args:
            df: DataFrame with feature columns, label column, and ``as_of``.
                Must be sorted by ``as_of``.
            feature_cols: Feature column names.
            label_col: Label column name.
            lookback: Sequence length (number of time steps).
            n_epochs: Maximum training epochs.
            patience: Early stopping patience.
            batch_size: Training batch size.
            lr: Learning rate.
            val_frac: Fraction of sequences for validation (temporal split).
            hidden_dim: TFT hidden dimension.
            n_heads: Number of attention heads.
            n_layers: Number of LSTM layers.
            dropout: Dropout rate.
            random_state: Random seed.
            use_variable_selection: Enable GRN variable selection (V2).
            multi_horizon: Enable multi-horizon heads -- 1d/3d/7d (V2).
            use_quantiles: Enable quantile regression -- 0.1/0.5/0.9 (V2).
            horizon_loss_weight: Weight for auxiliary horizon losses.
            quantile_loss_weight: Weight for quantile regression loss.

        Returns:
            Trained TFTCryptoModel.
        """
        from sibyl.domains.crypto.tft_model import TFTCryptoModel

        if torch is None:
            raise ImportError("TFT trainer requires torch. pip install 'sibyl[deep]'")

        torch.manual_seed(random_state)

        # Sort by time
        df_sorted = df.sort_values("as_of").reset_index(drop=True)

        # Build sliding windows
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

        # Fit per-feature z-score on the TRAIN split, apply to both, persist
        # with the model (no train/serve skew). Unnormalized features degrade
        # the sequence nets (the 2026-06-02 Mamba saturation; TFT degrades to
        # base-rate ~0.5). Normalize BEFORE nan_to_num so missing → feature
        # mean (0 after centering).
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

        # Create model
        input_dim = len(feature_cols)
        model = TFTCryptoModel(
            input_dim=input_dim,
            lookback=lookback,
            hidden_dim=hidden_dim,
            n_heads=n_heads,
            n_layers=n_layers,
            dropout=dropout,
            use_variable_selection=use_variable_selection,
            multi_horizon=multi_horizon,
            use_quantiles=use_quantiles,
        )
        model._normalizer = normalizer

        # Verify accelerator works with this model (LSTM+MIOpen can fail on ROCm)
        if device.type in ("cuda", "mps"):
            try:
                model._net.to(device)
                with torch.no_grad():
                    model._net(X_train[:1].to(device))
            except RuntimeError:
                logger.warning("Accelerator forward pass failed, falling back to CPU")
                device = torch.device("cpu")
                model._net.to(device)
        logger.info("TFT training on %s", device)

        X_train = X_train.to(device)
        y_train = y_train.to(device)
        X_val = X_val.to(device)
        y_val = y_val.to(device)

        train_ds = TensorDataset(X_train, y_train)
        train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)

        # Training loop
        optimizer = torch.optim.Adam(model._net.parameters(), lr=lr)
        criterion = nn.BCELoss()

        best_val_loss = float("inf")
        patience_counter = 0
        best_state = None

        with log_timing(logger, "tft_train_loop"):
            for epoch in range(n_epochs):
                # Train
                model._net.train()
                train_loss = 0.0
                n_batches = 0
                for xb, yb in train_loader:
                    optimizer.zero_grad()
                    out = model._net(xb)

                    # V2: dict output in training mode
                    if isinstance(out, dict):
                        pred = out["probability"].squeeze(-1)
                    else:
                        pred = out.squeeze(-1)

                    loss = criterion(pred, yb)

                    # Auxiliary losses (V2)
                    if isinstance(out, dict):
                        if multi_horizon:
                            for key in ("horizon_1d", "horizon_3d", "horizon_7d"):
                                if key in out:
                                    h_loss = criterion(out[key].squeeze(-1), yb)
                                    loss = loss + horizon_loss_weight * h_loss
                        if use_quantiles and "quantiles" in out:
                            q_loss = _quantile_loss(out["quantiles"], yb)
                            loss = loss + quantile_loss_weight * q_loss

                    loss.backward()
                    optimizer.step()
                    train_loss += loss.item()
                    n_batches += 1

                avg_train_loss = train_loss / max(n_batches, 1)

                # Validate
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

                if (epoch + 1) % 10 == 0:
                    logger.info(
                        "TFT epoch %d/%d: train_loss=%.4f, val_loss=%.4f",
                        epoch + 1,
                        n_epochs,
                        avg_train_loss,
                        val_loss,
                    )

                if patience_counter >= patience:
                    logger.info(
                        "TFT early stopping at epoch %d (patience=%d)",
                        epoch + 1,
                        patience,
                    )
                    break

            # Restore best model
            if best_state is not None:
                model._net.load_state_dict(best_state)

            model._fitted = True

        # Compute val accuracy for logging
        model._net.eval()
        with torch.no_grad():
            val_probs = model._net(X_val).squeeze(-1).cpu().numpy()
            val_preds = (val_probs > 0.5).astype(int)
            val_acc = float(np.mean(val_preds == y_seq[n_train:]))
        model._net.to("cpu")

        logger.info(
            "TFT training complete: %d sequences, %d epochs, val_loss=%.4f, val_acc=%.3f",
            n_train,
            epoch + 1,
            best_val_loss,
            val_acc,
        )

        return model

    def _build_sequences(
        self,
        df: pd.DataFrame,
        feature_cols: list[str],
        label_col: str,
        lookback: int,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Build sliding-window sequences from DataFrame.

        Returns:
            (X_seq, y_seq) where X_seq has shape (n_sequences, lookback, n_features)
            and y_seq has shape (n_sequences,).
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

        X_seq = np.array(sequences, dtype=np.float32)
        y_seq = np.array(seq_labels, dtype=np.float32)

        return X_seq, y_seq
