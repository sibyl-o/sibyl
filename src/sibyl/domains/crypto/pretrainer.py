"""Masked Autoencoder pretraining for crypto DL experts.

Self-supervised pretraining on the full unlabeled OHLCV history before
fine-tuning on labeled data.  Learns temporal representations by
reconstructing randomly masked time steps.

Workflow:
    1. Build feature sequences from ALL historical data (no labels needed)
    2. Train MaskedAutoencoderNetwork with MSE reconstruction loss
    3. Save encoder weights to models/crypto_vN/pretrained_encoder.pt
    4. DL trainers load pretrained encoder for fine-tuning

Usage::

    from sibyl.domains.crypto.pretrainer import MaskedAutoencoderPretrainer

    pretrainer = MaskedAutoencoderPretrainer()
    encoder_path = pretrainer.pretrain(
        df=full_ohlcv_df,
        feature_cols=feature_names,
        output_dir=Path("models/crypto_v14"),
    )
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

from sibyl.atomic_io import atomic_torch_save  # noqa: E402
from sibyl.learning.device import get_device  # noqa: E402

try:
    import torch
except ImportError:
    torch = None  # type: ignore[assignment]


class MaskedAutoencoderPretrainer:
    """Orchestrate self-supervised pretraining on unlabeled sequences.

    Parameters:
        lookback: Sequence length for sliding windows.
        patch_size: Patch size (must match PatchTST).
        d_model: Transformer hidden dimension.
        n_heads: Number of attention heads.
        n_layers: Transformer encoder layers.
        d_ff: Feed-forward dimension.
        mask_ratio: Fraction of patches to mask per sample.
        n_epochs: Number of pretraining epochs.
        batch_size: Training batch size.
        learning_rate: Adam learning rate.
        patience: Early stopping patience.
    """

    def __init__(
        self,
        lookback: int = 30,
        patch_size: int = 6,
        d_model: int = 32,
        n_heads: int = 4,
        n_layers: int = 3,
        d_ff: int = 64,
        mask_ratio: float = 0.4,
        n_epochs: int = 50,
        batch_size: int = 64,
        learning_rate: float = 1e-3,
        patience: int = 5,
    ) -> None:
        if torch is None:
            raise ImportError("Pretrainer requires PyTorch.")

        self._lookback = lookback
        self._patch_size = patch_size
        self._d_model = d_model
        self._n_heads = n_heads
        self._n_layers = n_layers
        self._d_ff = d_ff
        self._mask_ratio = mask_ratio
        self._n_epochs = n_epochs
        self._batch_size = batch_size
        self._lr = learning_rate
        self._patience = patience

    def _build_sequences(
        self,
        df: pd.DataFrame,
        feature_cols: list[str],
    ) -> np.ndarray:
        """Build sliding-window sequences (no labels).

        Returns:
            X_seq of shape (n_sequences, lookback, n_features).
        """
        features = df[feature_cols].values.astype(np.float32)
        n = len(df)
        if n < self._lookback:
            return np.empty((0, self._lookback, len(feature_cols)), dtype=np.float32)

        sequences = []
        for i in range(self._lookback, n):
            seq = features[i - self._lookback : i]
            sequences.append(seq)

        return np.array(sequences, dtype=np.float32)

    def pretrain(
        self,
        df: pd.DataFrame,
        feature_cols: list[str],
        output_dir: Path,
    ) -> Path | None:
        """Run self-supervised pretraining and save encoder weights.

        Args:
            df: Full historical DataFrame (all rows, no label needed).
            feature_cols: Feature column names to use.
            output_dir: Directory to save pretrained_encoder.pt.

        Returns:
            Path to saved encoder weights, or None on failure.
        """
        from sibyl.learning.masked_autoencoder import MaskedAutoencoderNetwork

        device = get_device()
        logger.info("MAE pretraining on device=%s", device)

        # Build sequences from all data
        X = self._build_sequences(df, feature_cols)
        n_seq = len(X)
        if n_seq < self._batch_size:
            logger.warning("Too few sequences for pretraining: %d", n_seq)
            return None

        logger.info(
            "MAE pretraining: %d sequences, %d features, lookback=%d",
            n_seq,
            len(feature_cols),
            self._lookback,
        )

        # Replace NaN with 0 for pretraining
        X = np.nan_to_num(X, nan=0.0)

        # Create model
        mae = MaskedAutoencoderNetwork(
            n_features=len(feature_cols),
            lookback=self._lookback,
            patch_size=self._patch_size,
            d_model=self._d_model,
            n_heads=self._n_heads,
            n_layers=self._n_layers,
            d_ff=self._d_ff,
        ).to(device)

        optimizer = torch.optim.Adam(mae.parameters(), lr=self._lr)

        # Training loop
        best_loss = float("inf")
        epochs_no_improve = 0
        n_batches = max(1, n_seq // self._batch_size)

        for epoch in range(self._n_epochs):
            # Shuffle
            perm = np.random.permutation(n_seq)
            epoch_loss = 0.0

            mae.train()
            for b in range(n_batches):
                start = b * self._batch_size
                end = min(start + self._batch_size, n_seq)
                idx = perm[start:end]

                batch = torch.from_numpy(X[idx]).to(device)
                loss = mae.forward_pretrain(batch, mask_ratio=self._mask_ratio)

                optimizer.zero_grad()
                loss.backward()
                optimizer.step()

                epoch_loss += loss.item()

            avg_loss = epoch_loss / n_batches

            if avg_loss < best_loss - 1e-6:
                best_loss = avg_loss
                epochs_no_improve = 0
                # Save best encoder
                best_state = mae.get_encoder_state_dict()
            else:
                epochs_no_improve += 1

            if epoch % 10 == 0 or epochs_no_improve >= self._patience:
                logger.info(
                    "MAE epoch %d/%d: loss=%.6f (best=%.6f)",
                    epoch + 1,
                    self._n_epochs,
                    avg_loss,
                    best_loss,
                )

            if epochs_no_improve >= self._patience:
                logger.info("MAE early stop at epoch %d", epoch + 1)
                break

        # Save encoder weights. Single artifact, no paired config file to
        # hash-verify against (this is a standalone pretraining output, not a
        # save()/load() checkpoint pair) — atomic write only.
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        encoder_path = output_dir / "pretrained_encoder.pt"
        atomic_torch_save(best_state, encoder_path)
        logger.info(
            "MAE encoder saved to %s (loss=%.6f, %d epochs)", encoder_path, best_loss, epoch + 1
        )

        return encoder_path
