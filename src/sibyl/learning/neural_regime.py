"""LSTM-based neural regime detector with knowledge distillation from HMM.

Architecture: LSTM(3, 32, 2 layers) -> Linear(32, 3) -> softmax (~15K params).
Input features: [log_returns, rolling_7d_vol, log_volume].
Output: soft regime probabilities (bull/neutral/bear) matching HMM semantics.

Trained via knowledge distillation: the HMMRegimeDetector provides hard labels
(0=bear, 1=neutral, 2=bull) and the LSTM learns to approximate its posteriors
while capturing temporal dependencies the HMM misses.

Drop-in complement for HMMRegimeDetector -- same ``predict()`` dict format
(different key names: ``regime`` vs ``hmm_regime``).

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import CheckpointIntegrityError, atomic_checkpoint_save, sha256_file

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]


def _check_torch() -> None:
    """Raise ImportError if torch is not available."""
    if torch is None:
        raise ImportError(
            "NeuralRegimeDetector requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class NeuralRegimeConfig:
    """Configuration for NeuralRegimeDetector."""

    n_states: int = 3
    hidden_size: int = 32
    n_layers: int = 2
    dropout: float = 0.1
    seq_len: int = 30

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> NeuralRegimeConfig:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

_BaseModule = nn.Module if nn is not None else object


class _RegimeLSTM(_BaseModule):  # type: ignore[valid-type, misc]
    """LSTM encoder with 3-class softmax head for regime classification.

    Input:  (batch, seq_len, 3)  -- [log_returns, rolling_vol, log_volume]
    Output: (batch, n_states)    -- softmax probabilities
    """

    INPUT_DIM = 3  # log_returns, rolling_7d_vol, log_volume

    def __init__(
        self,
        n_states: int = 3,
        hidden_size: int = 32,
        n_layers: int = 2,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.lstm = nn.LSTM(
            input_size=self.INPUT_DIM,
            hidden_size=hidden_size,
            num_layers=n_layers,
            batch_first=True,
            dropout=dropout if n_layers > 1 else 0.0,
        )
        self.head = nn.Linear(hidden_size, n_states)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass.

        Args:
            x: (batch, seq_len, 3) input tensor.

        Returns:
            (batch, n_states) softmax probabilities.
        """
        x = torch.nan_to_num(x, nan=0.0)
        # h_n shape: (n_layers, batch, hidden_size)
        _, (h_n, _) = self.lstm(x)
        # Use last layer's hidden state
        last_hidden = h_n[-1]  # (batch, hidden_size)
        logits: torch.Tensor = self.head(last_hidden)  # (batch, n_states)
        return logits


# ---------------------------------------------------------------------------
# Detector (numpy interface wrapper)
# ---------------------------------------------------------------------------


class NeuralRegimeDetector:
    """LSTM-based regime detector with soft regime probabilities.

    Outputs the same semantic dict as HMMRegimeDetector but with different
    key names: ``regime``, ``bull_prob``, ``neutral_prob``, ``bear_prob``.

    Example::

        detector = NeuralRegimeDetector.load("models/crypto_v9/neural_regime")
        result = detector.predict(features_3d)
        # {"regime": 0, "bull_prob": 0.72, "neutral_prob": 0.21, "bear_prob": 0.07}

        # Or from raw prices:
        result = detector.predict_from_prices(close_prices)
    """

    def __init__(self, config: NeuralRegimeConfig | None = None) -> None:
        _check_torch()
        self._config = config or NeuralRegimeConfig()
        self._net = _RegimeLSTM(
            n_states=self._config.n_states,
            hidden_size=self._config.hidden_size,
            n_layers=self._config.n_layers,
            dropout=self._config.dropout,
        )
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    @property
    def config(self) -> NeuralRegimeConfig:
        return self._config

    def predict(self, features: np.ndarray) -> dict[str, Any]:
        """Predict regime from feature array.

        Args:
            features: Array of shape ``(seq_len, 3)`` or ``(batch, seq_len, 3)``
                with columns [log_returns, rolling_7d_vol, log_volume].
                Only the last sequence is used for single-point prediction.

        Returns:
            Dict with regime (int), bull_prob, neutral_prob, bear_prob.
            Returns NaN values if not fitted or on error.
        """
        nan_result: dict[str, float] = {
            "regime": float("nan"),
            "bull_prob": float("nan"),
            "neutral_prob": float("nan"),
            "bear_prob": float("nan"),
        }

        if not self._fitted:
            return nan_result

        try:
            arr = np.asarray(features, dtype=np.float32)

            # Accept (seq_len, 3) -> add batch dim
            if arr.ndim == 2:
                arr = arr[np.newaxis, ...]  # (1, seq_len, 3)

            if arr.ndim != 3 or arr.shape[2] != 3:
                return nan_result

            self._net.eval()
            with torch.no_grad():
                x = torch.from_numpy(arr)
                logits = self._net(x)  # (batch, n_states)
                probs = torch.softmax(logits, dim=-1)
                # Use last batch element
                p = probs[-1].numpy()

            regime = int(np.argmax(p))
            # Learning C1+C6: Explicit label convention matching HMM:
            # Index 0 = bear (lowest mean return), last = bull (highest).
            # HMM sorts states ascending by mean, neural regime distills
            # from HMM labels, so convention must match.
            return {
                "regime": float(regime),
                "bull_prob": float(p[-1]),  # highest index = bull
                "neutral_prob": float(p[1]) if len(p) > 2 else 0.0,
                "bear_prob": float(p[0]),  # lowest index = bear
                "_label_convention": "ascending_by_mean_return",
            }
        except Exception:
            logger.warning("NeuralRegimeDetector.predict() failed", exc_info=True)
            return nan_result

    def predict_from_prices(self, prices: np.ndarray) -> dict[str, Any]:
        """Predict regime from a raw price series.

        Computes log_returns, rolling 7-bar volatility, and approximate
        log_volume from |returns| as a proxy.

        Args:
            prices: 1D array of close prices (need at least seq_len + 8).

        Returns:
            Dict with regime, bull_prob, neutral_prob, bear_prob.
        """
        nan_result: dict[str, float] = {
            "regime": float("nan"),
            "bull_prob": float("nan"),
            "neutral_prob": float("nan"),
            "bear_prob": float("nan"),
        }

        prices = np.asarray(prices, dtype=np.float64)
        if len(prices) < 9:
            return nan_result

        # Log returns
        log_returns = np.diff(np.log(np.maximum(prices, 1e-10)))

        # Rolling 7-bar volatility
        rolling_vol = np.array(
            [np.std(log_returns[max(0, i - 6) : i + 1]) for i in range(len(log_returns))]
        )

        # Approximate log_volume from |returns| (proxy when volume unavailable)
        log_volume = np.log1p(np.abs(log_returns) * 1e6)

        # Stack features: (T, 3)
        features = np.column_stack([log_returns, rolling_vol, log_volume])

        # Use last seq_len steps
        seq_len = self._config.seq_len
        if len(features) < seq_len:
            # Pad with zeros at the front
            pad = np.zeros((seq_len - len(features), 3))
            features = np.vstack([pad, features])

        features = features[-seq_len:]  # (seq_len, 3)
        return self.predict(features)

    def save(self, path: str | Path) -> None:
        """Save model to directory (config.json + neural_regime.pt)."""
        _check_torch()
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        config_data = self._config.to_dict()
        config_data["fitted"] = self._fitted

        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._net.state_dict(),
            save_dir / "neural_regime.pt",
            config_data,
            save_dir / "config.json",
        )
        logger.info("NeuralRegimeDetector saved to %s", save_dir)

    @classmethod
    def load(cls, path: str | Path) -> NeuralRegimeDetector:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "neural_regime.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"neural_regime checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and neural_regime.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        fitted = meta.pop("fitted", True)
        config = NeuralRegimeConfig.from_dict(meta)
        detector = cls(config=config)
        detector._net.load_state_dict(
            torch.load(weights_path, weights_only=True, map_location="cpu"),
        )
        detector._fitted = fitted
        return detector


# ---------------------------------------------------------------------------
# Trainer (knowledge distillation from HMM labels)
# ---------------------------------------------------------------------------


class NeuralRegimeTrainer:
    """Train a NeuralRegimeDetector via knowledge distillation from HMM labels.

    Builds sliding-window sequences from returns/vol/volume and trains the
    LSTM to predict HMM-assigned regime labels (0=bear, 1=neutral, 2=bull).

    Example::

        trainer = NeuralRegimeTrainer()
        detector = trainer.train(
            returns=log_returns,
            rolling_vol=rolling_7d_vol,
            log_volume=log_vol,
            hmm_labels=hmm_regime_array,
        )
        if detector is not None:
            detector.save("models/crypto_v9/neural_regime")
    """

    def _build_sequences(
        self,
        returns: np.ndarray,
        rolling_vol: np.ndarray,
        log_volume: np.ndarray,
        labels: np.ndarray,
        seq_len: int,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Build sliding-window sequences for training.

        Args:
            returns: 1D log returns array (T,).
            rolling_vol: 1D rolling volatility array (T,).
            log_volume: 1D log-volume array (T,).
            labels: 1D integer regime labels (T,).
            seq_len: Sequence length for each window.

        Returns:
            (X, y) where X has shape (N, seq_len, 3) and y has shape (N,) int64.
        """
        T = len(returns)
        if T < seq_len:
            return (
                np.empty((0, seq_len, 3), dtype=np.float32),
                np.empty((0,), dtype=np.int64),
            )

        features = np.column_stack([returns, rolling_vol, log_volume])  # (T, 3)

        sequences = []
        seq_labels = []
        for i in range(seq_len, T):
            seq = features[i - seq_len : i]  # (seq_len, 3)
            sequences.append(seq)
            seq_labels.append(labels[i])

        X = np.array(sequences, dtype=np.float32)
        y = np.array(seq_labels, dtype=np.int64)
        return X, y

    def train(
        self,
        returns: np.ndarray,
        rolling_vol: np.ndarray,
        log_volume: np.ndarray,
        hmm_labels: np.ndarray,
        *,
        seq_len: int = 30,
        n_epochs: int = 50,
        patience: int = 5,
        batch_size: int = 64,
        lr: float = 1e-3,
        val_frac: float = 0.2,
        hidden_size: int = 32,
        n_layers: int = 2,
        dropout: float = 0.1,
        n_states: int = 3,
        random_state: int = 42,
        output_dir: str | Path | None = None,
    ) -> NeuralRegimeDetector | None:
        """Train neural regime detector via distillation from HMM labels.

        Args:
            returns: 1D log-returns array.
            rolling_vol: 1D rolling volatility array.
            log_volume: 1D log-volume array.
            hmm_labels: 1D integer regime labels from HMM (0/1/2).
            seq_len: Sliding window length.
            n_epochs: Maximum training epochs.
            patience: Early stopping patience (epochs without improvement).
            batch_size: Training mini-batch size.
            lr: Adam learning rate.
            val_frac: Fraction of sequences for temporal validation split.
            hidden_size: LSTM hidden dimension.
            n_layers: Number of LSTM layers.
            dropout: Dropout rate.
            n_states: Number of regime states.
            random_state: Random seed for reproducibility.
            output_dir: If given, save trained model here.

        Returns:
            Fitted NeuralRegimeDetector, or None if insufficient data.
        """
        _check_torch()
        from torch.utils.data import DataLoader, TensorDataset

        returns = np.asarray(returns, dtype=np.float64)
        rolling_vol = np.asarray(rolling_vol, dtype=np.float64)
        log_volume = np.asarray(log_volume, dtype=np.float64)
        hmm_labels = np.asarray(hmm_labels, dtype=np.int64)

        # Build sequences
        X, y = self._build_sequences(returns, rolling_vol, log_volume, hmm_labels, seq_len)

        if len(X) < 10:
            logger.warning(
                "Too few sequences for training: %d (need >= 10). Provide at least %d time steps.",
                len(X),
                seq_len + 10,
            )
            return None

        torch.manual_seed(random_state)

        # Temporal split with gap to prevent overlapping sequences (Learning C5)
        n_val = max(1, int(len(X) * val_frac))
        gap = seq_len  # embargo gap = sequence length
        n_train = len(X) - n_val - gap
        if n_train < seq_len:
            n_train = len(X) - n_val  # fall back to no gap if too small

        X_train = torch.from_numpy(X[:n_train])
        y_train = torch.from_numpy(y[:n_train])
        X_val = torch.from_numpy(X[n_train:])
        y_val = torch.from_numpy(y[n_train:])

        train_ds = TensorDataset(X_train, y_train)
        train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)

        # Create detector
        config = NeuralRegimeConfig(
            n_states=n_states,
            hidden_size=hidden_size,
            n_layers=n_layers,
            dropout=dropout,
            seq_len=seq_len,
        )
        detector = NeuralRegimeDetector(config=config)

        # Training loop
        optimizer = torch.optim.Adam(detector._net.parameters(), lr=lr)
        criterion = nn.CrossEntropyLoss()

        best_val_loss = float("inf")
        patience_counter = 0
        best_state: dict | None = None

        for epoch in range(n_epochs):
            # Train phase
            detector._net.train()
            train_loss = 0.0
            n_batches = 0
            for xb, yb in train_loader:
                optimizer.zero_grad()
                logits = detector._net(xb)  # (B, n_states)
                loss = criterion(logits, yb)
                loss.backward()
                optimizer.step()
                train_loss += loss.item()
                n_batches += 1

            avg_train_loss = train_loss / max(n_batches, 1)

            # Validation phase
            detector._net.eval()
            with torch.no_grad():
                val_logits = detector._net(X_val)
                val_loss = criterion(val_logits, y_val).item()

            if val_loss < best_val_loss:
                best_val_loss = val_loss
                patience_counter = 0
                best_state = {k: v.clone() for k, v in detector._net.state_dict().items()}
            else:
                patience_counter += 1

            if (epoch + 1) % 10 == 0:
                logger.info(
                    "NeuralRegime epoch %d/%d: train_loss=%.4f, val_loss=%.4f",
                    epoch + 1,
                    n_epochs,
                    avg_train_loss,
                    val_loss,
                )

            if patience_counter >= patience:
                logger.info(
                    "NeuralRegime early stopping at epoch %d (patience=%d)",
                    epoch + 1,
                    patience,
                )
                break

        # Restore best weights
        if best_state is not None:
            detector._net.load_state_dict(best_state)

        detector._fitted = True

        # Log validation accuracy
        detector._net.eval()
        with torch.no_grad():
            val_logits = detector._net(X_val)
            val_preds = val_logits.argmax(dim=-1).numpy()
            val_acc = float(np.mean(val_preds == y[n_train:]))

        logger.info(
            "NeuralRegime training complete: %d sequences, %d epochs, val_loss=%.4f, val_acc=%.3f",
            n_train,
            epoch + 1,
            best_val_loss,
            val_acc,  # noqa: F821
        )

        # Optionally save
        if output_dir is not None:
            detector.save(output_dir)

        return detector
