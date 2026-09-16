"""Tokenized-OHLCV Transformer for crypto probability prediction.

Architecture: Linear tokenizer → sinusoidal positional encoding →
TransformerEncoder (2 layers, d_model=64, 4 heads) → mean-pool →
sigmoid head.  ~100K parameters, designed to train from raw OHLCV
return sequences in <5 min on CPU.

The model operates directly on OHLCV *returns* (pct-change for price
columns, clipped log-change for volume), capturing temporal patterns
(momentum regimes, volatility clustering) that XGBoost's IID treatment
misses.

Integrates as a DirichletStacker expert alongside XGBoost, Black-Scholes,
OptionsImplied, TabPFN, TFT, Mamba, and PatchTST.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from sibyl.atomic_io import CheckpointIntegrityError, atomic_checkpoint_save, sha256_file
from sibyl.learning.device import get_device
from sibyl.learning.sequence_expert import SequenceExpert
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]


def _check_torch() -> None:
    if torch is None:
        raise ImportError(
            "ChronosLiteModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


_BaseModule = nn.Module if nn is not None else object


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class ChronosLiteConfig:
    """Hyperparameters for ChronosLite."""

    lookback: int = 64
    n_channels: int = 5  # OHLCV return channels
    d_model: int = 64
    n_heads: int = 4
    n_layers: int = 2
    dim_ff: int = 128
    dropout: float = 0.1

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> ChronosLiteConfig:
        # Only pass known fields to avoid TypeErrors on extra keys
        known = (
            {f.name for f in field().__class__.__dataclass_fields__.values()}
            if False
            else {
                "lookback",
                "n_channels",
                "d_model",
                "n_heads",
                "n_layers",
                "dim_ff",
                "dropout",
            }
        )
        return cls(**{k: v for k, v in d.items() if k in known})


# ---------------------------------------------------------------------------
# Sinusoidal Positional Encoding
# ---------------------------------------------------------------------------


class _SinusoidalPE(_BaseModule):  # type: ignore[valid-type, misc]
    """Fixed sinusoidal positional encoding (Vaswani et al. 2017)."""

    def __init__(self, d_model: int, max_len: int = 512) -> None:
        super().__init__()
        pe = torch.zeros(max_len, d_model)
        position = torch.arange(0, max_len, dtype=torch.float32).unsqueeze(1)
        div_term = torch.exp(
            torch.arange(0, d_model, 2, dtype=torch.float32) * (-math.log(10000.0) / d_model)
        )
        pe[:, 0::2] = torch.sin(position * div_term)
        pe[:, 1::2] = torch.cos(position * div_term)
        # Register as buffer (not a parameter) so it moves with .to(device)
        self.register_buffer("pe", pe.unsqueeze(0))  # (1, max_len, d_model)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Add positional encoding: (B, L, D) -> (B, L, D)."""
        return x + self.pe[:, : x.size(1)]  # type: ignore[index, no-any-return]


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------


class _ChronosLiteNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Linear tokenizer -> sinusoidal PE -> TransformerEncoder -> mean-pool -> sigmoid."""

    def __init__(
        self,
        n_channels: int = 5,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dim_ff: int = 128,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        # Tokenizer: project OHLCV returns to d_model
        self.tokenizer = nn.Linear(n_channels, d_model)

        # Positional encoding
        self.pos_enc = _SinusoidalPE(d_model)

        # Transformer encoder
        encoder_layer = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=n_heads,
            dim_feedforward=dim_ff,
            dropout=dropout,
            batch_first=True,
            activation="gelu",
        )
        self.encoder = nn.TransformerEncoder(
            encoder_layer,
            num_layers=n_layers,
        )

        self.norm = nn.LayerNorm(d_model)

        # Output head: mean-pool -> linear -> sigmoid
        self.output_head = nn.Sequential(
            nn.Linear(d_model, 1),
            nn.Sigmoid(),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass: (B, L, n_channels) -> (B, 1) probabilities."""
        # Tokenize OHLCV returns
        h = self.tokenizer(x)  # (B, L, d_model)

        # Add positional encoding
        h = self.pos_enc(h)  # (B, L, d_model)

        # Transformer encoder
        h = self.encoder(h)  # (B, L, d_model)
        h = self.norm(h)

        # Mean-pool over sequence dimension
        h = h.mean(dim=1)  # (B, d_model)

        # Classification head
        out: torch.Tensor = self.output_head(h)  # (B, 1)
        return out


# ---------------------------------------------------------------------------
# Wrapper model (numpy in / numpy out)
# ---------------------------------------------------------------------------


class ChronosLiteModel(SequenceExpert):
    """Tokenized-OHLCV Transformer for crypto probability prediction.

    Input: (batch, lookback, n_channels) raw OHLCV return sequences
    Output: P(contract settles YES) as a probability

    Designed to integrate as a DirichletStacker expert via predict_proba().
    """

    def __init__(
        self,
        lookback: int = 64,
        n_channels: int = 5,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dim_ff: int = 128,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self._lookback = lookback
        self.n_channels = n_channels
        self.d_model = d_model
        self.n_heads = n_heads
        self.n_layers = n_layers
        self.dim_ff = dim_ff
        self.dropout = dropout

        self._net = _ChronosLiteNetwork(
            n_channels=n_channels,
            d_model=d_model,
            n_heads=n_heads,
            n_layers=n_layers,
            dim_ff=dim_ff,
            dropout=dropout,
        )
        self._fitted = False

    @property
    def lookback(self) -> int:
        return self._lookback

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict_proba(self, X_seq: np.ndarray) -> np.ndarray | float:
        """Predict probabilities from OHLCV return sequences.

        Args:
            X_seq: Array of shape (batch, lookback, n_channels) or
                   (lookback, n_channels) for a single sample.

        Returns:
            Array of probabilities, shape (batch,) or scalar for single sample.
        """
        _check_torch()

        if not self._fitted:
            raise RuntimeError("ChronosLiteModel has not been trained. Call train() first.")

        single = X_seq.ndim == 2
        if single:
            X_seq = X_seq[np.newaxis, ...]  # (1, L, C)

        self._net.eval()
        with torch.no_grad():
            x = torch.from_numpy(X_seq.astype(np.float32))
            x = torch.nan_to_num(x, nan=0.0)
            probs = self._net(x).squeeze(-1).cpu().numpy()

        return float(probs[0]) if single else probs

    def predict_single(self, feature_sequence: np.ndarray) -> float:
        """Predict a single probability from a (lookback, n_channels) array.

        Convenience wrapper for DirichletStacker integration.
        """
        prob = self.predict_proba(feature_sequence)
        if isinstance(prob, np.ndarray):
            return float(prob.item())
        return float(prob)

    def save(self, path: str) -> None:
        """Save model to directory (config.json + chronos_lite.pt)."""
        _check_torch()
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        meta = {
            "lookback": self._lookback,
            "n_channels": self.n_channels,
            "d_model": self.d_model,
            "n_heads": self.n_heads,
            "n_layers": self.n_layers,
            "dim_ff": self.dim_ff,
            "dropout": self.dropout,
            "fitted": self._fitted,
        }
        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._net.state_dict(), save_dir / "chronos_lite.pt", meta, save_dir / "config.json"
        )

    @classmethod
    def load(cls, path: str) -> ChronosLiteModel:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "chronos_lite.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"chronos_lite checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and chronos_lite.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        model = cls(
            lookback=meta.get("lookback", 64),
            n_channels=meta.get("n_channels", 5),
            d_model=meta.get("d_model", 64),
            n_heads=meta.get("n_heads", 4),
            n_layers=meta.get("n_layers", 2),
            dim_ff=meta.get("dim_ff", 128),
            dropout=meta.get("dropout", 0.1),
        )
        model._net.load_state_dict(
            torch.load(weights_path, weights_only=True, map_location="cpu"),
        )
        model._fitted = meta.get("fitted", True)
        return model


# ---------------------------------------------------------------------------
# Trainer
# ---------------------------------------------------------------------------


class ChronosLiteTrainer:
    """Train a ChronosLite model from raw OHLCV data.

    Unlike the TFT trainer (which uses pre-extracted feature DataFrames),
    this trainer works directly with OHLCV price/volume data, computing
    returns internally.  This makes it suitable for training on raw
    market data with minimal preprocessing.

    Example::

        trainer = ChronosLiteTrainer()
        model = trainer.train(
            ohlcv_df=ohlcv,       # columns: open, high, low, close, volume
            labels_df=labels,     # columns: as_of, label
            lookback=64,
            output_dir="models/crypto_v10/chronos_lite",
        )
    """

    @staticmethod
    def _build_ohlcv_returns(ohlcv_df: pd.DataFrame) -> np.ndarray:
        """Convert OHLCV DataFrame to (n-1, 5) return matrix.

        Price columns (open, high, low, close) use simple pct-change.
        Volume uses clipped log-ratio to avoid div-by-zero and extreme
        spikes.

        Args:
            ohlcv_df: DataFrame with columns ``open``, ``high``, ``low``,
                      ``close``, ``volume`` (in that order or named).

        Returns:
            (n-1, 5) float32 array of returns.
        """
        cols = ["open", "high", "low", "close", "volume"]
        if all(c in ohlcv_df.columns for c in cols):
            df = ohlcv_df[cols].copy()
        else:
            # Assume first 5 columns are OHLCV in order
            df = ohlcv_df.iloc[:, :5].copy()
            df.columns = cols

        vals = df.values.astype(np.float64)

        # Price returns: pct-change for first 4 columns
        price_prev = vals[:-1, :4]
        price_curr = vals[1:, :4]
        # Avoid div-by-zero: clip denominator away from zero
        price_prev_safe = np.where(
            np.abs(price_prev) < 1e-12,
            1e-12,
            price_prev,
        )
        price_returns = (price_curr - price_prev) / np.abs(price_prev_safe)

        # Volume returns: log-ratio with clipped denominator
        vol_prev = np.clip(vals[:-1, 4], 1.0, None)  # floor at 1
        vol_curr = np.clip(vals[1:, 4], 1.0, None)
        vol_returns = np.log(vol_curr / vol_prev)

        returns = np.column_stack([price_returns, vol_returns]).astype(np.float32)

        # Replace any remaining inf/nan
        returns = np.nan_to_num(returns, nan=0.0, posinf=0.0, neginf=0.0)

        return returns

    @staticmethod
    def _build_sequences(
        returns: np.ndarray,
        labels_df: pd.DataFrame,
        lookback: int = 64,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Build sliding-window sequences from return matrix and labels.

        Each window of ``lookback`` consecutive return rows becomes one
        sequence.  The label for the window is the label of the *last*
        return row.

        Args:
            returns: (n, 5) return matrix from ``_build_ohlcv_returns``.
            labels_df: DataFrame with ``label`` column (0/1), aligned by
                       row index to ``returns`` (first ``len(labels_df)``
                       returns are used).
            lookback: Sequence length.

        Returns:
            (X, y) where X has shape (n_seq, lookback, 5) and y has
            shape (n_seq,) with values in {0, 1}.
        """
        labels = labels_df["label"].values.astype(np.float32)
        n = min(len(returns), len(labels))

        if n < lookback:
            return (
                np.empty((0, lookback, returns.shape[1]), dtype=np.float32),
                np.empty((0,), dtype=np.float32),
            )

        sequences: list[np.ndarray] = []
        seq_labels: list[float] = []

        for i in range(lookback, n):
            seq = returns[i - lookback : i]  # (lookback, 5)
            sequences.append(seq)
            seq_labels.append(labels[i])

        X = np.array(sequences, dtype=np.float32)
        y = np.array(seq_labels, dtype=np.float32)
        return X, y

    def train(
        self,
        ohlcv_df: pd.DataFrame,
        labels_df: pd.DataFrame,
        *,
        lookback: int = 64,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dim_ff: int = 128,
        dropout: float = 0.1,
        n_epochs: int = 50,
        patience: int = 5,
        batch_size: int = 64,
        lr: float = 1e-3,
        val_frac: float = 0.2,
        random_state: int = 42,
        output_dir: str | None = None,
    ) -> ChronosLiteModel | None:
        """Train ChronosLite on raw OHLCV + labels.

        Args:
            ohlcv_df: OHLCV DataFrame (open, high, low, close, volume).
            labels_df: DataFrame with ``label`` column (binary 0/1).
            lookback: Sequence length (number of return time steps).
            d_model: Transformer model dimension.
            n_heads: Number of attention heads.
            n_layers: Number of TransformerEncoder layers.
            dim_ff: Feed-forward dimension in encoder.
            dropout: Dropout rate.
            n_epochs: Maximum training epochs.
            patience: Early-stopping patience.
            batch_size: Training batch size.
            lr: Learning rate.
            val_frac: Fraction of sequences for temporal validation.
            random_state: Random seed.
            output_dir: If provided, save trained model here.

        Returns:
            Trained ChronosLiteModel, or None if insufficient data.
        """
        if torch is None:
            raise ImportError("ChronosLiteTrainer requires torch. pip install 'sibyl[deep]'")

        from torch.utils.data import DataLoader, TensorDataset

        torch.manual_seed(random_state)

        # Build return sequences
        with log_timing(logger, "sequence_build"):
            returns = self._build_ohlcv_returns(ohlcv_df)
            X_seq, y_seq = self._build_sequences(returns, labels_df, lookback)

        min_samples = 2 * batch_size
        if len(X_seq) < min_samples:
            logger.warning(
                "ChronosLite: only %d sequences (need >= %d). Returning None.",
                len(X_seq),
                min_samples,
            )
            return None

        # Temporal split: last val_frac for validation
        n_val = max(1, int(len(X_seq) * val_frac))
        n_train = len(X_seq) - n_val

        device = get_device()

        X_train = torch.from_numpy(X_seq[:n_train])
        y_train = torch.from_numpy(y_seq[:n_train])
        X_val = torch.from_numpy(X_seq[n_train:])
        y_val = torch.from_numpy(y_seq[n_train:])

        # NaN safety
        X_train = torch.nan_to_num(X_train, nan=0.0)
        X_val = torch.nan_to_num(X_val, nan=0.0)

        # Create model
        n_channels = X_seq.shape[2]
        model = ChronosLiteModel(
            lookback=lookback,
            n_channels=n_channels,
            d_model=d_model,
            n_heads=n_heads,
            n_layers=n_layers,
            dim_ff=dim_ff,
            dropout=dropout,
        )

        if device.type in ("cuda", "mps"):
            try:
                model._net.to(device)
                with torch.no_grad():
                    model._net(X_train[:1].to(device))
            except RuntimeError:
                logger.warning("GPU forward pass failed, falling back to CPU")
                device = torch.device("cpu")
                model._net.to(device)
        logger.info("ChronosLite training on %s", device)

        X_train = X_train.to(device)
        y_train = y_train.to(device)
        X_val = X_val.to(device)
        y_val = y_val.to(device)

        train_ds = TensorDataset(X_train, y_train)
        train_loader = DataLoader(
            train_ds,
            batch_size=batch_size,
            shuffle=True,
        )

        # Training loop
        optimizer = torch.optim.Adam(model._net.parameters(), lr=lr)
        criterion = nn.BCELoss()

        best_val_loss = float("inf")
        patience_counter = 0
        best_state: dict | None = None

        with log_timing(logger, "chronos_train_loop"):
            for epoch in range(n_epochs):
                # Train phase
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

                # Validation phase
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
                        "ChronosLite epoch %d/%d: train_loss=%.4f, val_loss=%.4f",
                        epoch + 1,
                        n_epochs,
                        avg_train_loss,
                        val_loss,
                    )

                if patience_counter >= patience:
                    logger.info(
                        "ChronosLite early stopping at epoch %d (patience=%d)",
                        epoch + 1,
                        patience,
                    )
                    break

            # Restore best weights
            if best_state is not None:
                model._net.load_state_dict(best_state)

            model._fitted = True

        # Log validation accuracy
        model._net.eval()
        with torch.no_grad():
            val_probs = model._net(X_val).squeeze(-1).cpu().numpy()
            val_preds = (val_probs > 0.5).astype(int)
            val_acc = float(np.mean(val_preds == y_seq[n_train:]))
        model._net.to("cpu")

        logger.info(
            "ChronosLite training complete: %d sequences, %d epochs, val_loss=%.4f, val_acc=%.3f",
            n_train,
            epoch + 1,
            best_val_loss,
            val_acc,  # noqa: F821
        )

        if output_dir is not None:
            model.save(output_dir)
            logger.info("ChronosLite model saved to %s", output_dir)

        return model
