"""LSTM-based sports momentum model for sequence prediction.

Provides a shared LSTM encoder for capturing momentum/streakiness in
game-by-game features across any sports domain (NFL, MLB, NHL).  Merges
the ``lstm-sequence-models-for-momentum-capture`` and
``lstm-sequence-modeling-for-nhl`` research items into one reusable
component.

Architecture:
    _LSTMEncoder: Multi-layer LSTM (optional bidirectional) -> Linear head
    LSTMSportsModel: Numpy/Pandas interface wrapping the encoder

Usage::

    model = LSTMSportsModel(LSTMSportsConfig(input_dim=15, seq_length=10))
    history = model.fit(sequences_3d, labels_1d)
    probs = model.predict_proba(sequences_3d)
    hidden = model.extract_hidden(sequences_3d)  # as features for XGBoost

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import pandas as pd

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
            "LSTMSportsModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LSTMSportsConfig:
    """Configuration for LSTMSportsModel."""

    input_dim: int = 20
    hidden_dim: int = 64
    n_layers: int = 2
    dropout: float = 0.2
    seq_length: int = 10
    learning_rate: float = 1e-3
    n_epochs: int = 50
    bidirectional: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> LSTMSportsConfig:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

_BaseModule = nn.Module if nn is not None else object


class _LSTMEncoder(_BaseModule):  # type: ignore[valid-type, misc]
    """Multi-layer LSTM encoder with optional bidirectional mode.

    Input:  (batch, seq_length, input_dim)
    Output tuple:
        logits: (batch, 1) raw classification score
        hidden: (batch, effective_hidden_dim) last hidden state
    """

    def __init__(
        self,
        input_dim: int,
        hidden_dim: int,
        n_layers: int,
        dropout: float,
        bidirectional: bool,
    ) -> None:
        super().__init__()
        self.hidden_dim = hidden_dim
        self.bidirectional = bidirectional
        self.n_layers = n_layers
        self.effective_hidden = hidden_dim * (2 if bidirectional else 1)

        self.lstm = nn.LSTM(
            input_size=input_dim,
            hidden_size=hidden_dim,
            num_layers=n_layers,
            batch_first=True,
            dropout=dropout if n_layers > 1 else 0.0,
            bidirectional=bidirectional,
        )
        self.head = nn.Linear(self.effective_hidden, 1)

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Forward pass.

        Args:
            x: (batch, seq_length, input_dim) input tensor.

        Returns:
            Tuple of (logits, hidden) where logits is (batch, 1) and
            hidden is (batch, effective_hidden_dim).
        """
        x = torch.nan_to_num(x, nan=0.0)
        # h_n shape: (n_layers * n_directions, batch, hidden_dim)
        _, (h_n, _) = self.lstm(x)

        if self.bidirectional:
            # Concatenate forward and backward last-layer hidden states
            fwd = h_n[-2]  # (batch, hidden_dim)
            bwd = h_n[-1]  # (batch, hidden_dim)
            hidden = torch.cat([fwd, bwd], dim=-1)  # (batch, 2*hidden_dim)
        else:
            hidden = h_n[-1]  # (batch, hidden_dim)

        logits = self.head(hidden)  # (batch, 1)
        return logits, hidden


# ---------------------------------------------------------------------------
# Model (numpy interface)
# ---------------------------------------------------------------------------


class LSTMSportsModel:
    """LSTM model for sports momentum / sequence prediction.

    Wraps ``_LSTMEncoder`` with a numpy/pandas interface for easy integration
    into domain-specific training pipelines.

    Example::

        cfg = LSTMSportsConfig(input_dim=15, seq_length=10)
        model = LSTMSportsModel(cfg)
        history = model.fit(X_seq, y)       # X_seq: (N, 10, 15), y: (N,)
        proba = model.predict_proba(X_seq)  # (N,) probabilities
        feats = model.extract_hidden(X_seq) # (N, 64) hidden features
    """

    def __init__(self, config: LSTMSportsConfig | None = None) -> None:
        _check_torch()
        self._config = config or LSTMSportsConfig()
        self._net = _LSTMEncoder(
            input_dim=self._config.input_dim,
            hidden_dim=self._config.hidden_dim,
            n_layers=self._config.n_layers,
            dropout=self._config.dropout,
            bidirectional=self._config.bidirectional,
        )
        self._fitted = False

    @property
    def config(self) -> LSTMSportsConfig:
        return self._config

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    # ----- training --------------------------------------------------------

    def fit(
        self,
        sequences: np.ndarray,
        labels: np.ndarray,
        *,
        batch_size: int = 32,
        patience: int = 7,
        val_frac: float = 0.2,
        random_state: int | None = None,
    ) -> dict[str, list[float]]:
        """Train the LSTM on labelled sequences.

        Args:
            sequences: (N, seq_length, input_dim) float array.
            labels: (N,) binary labels (0 or 1).
            batch_size: Mini-batch size.
            patience: Early-stopping patience in epochs.
            val_frac: Fraction held out for temporal validation.
            random_state: If given, seed torch for reproducibility.

        Returns:
            Dict with ``train_loss`` and ``val_loss`` lists per epoch.
        """
        from torch.utils.data import DataLoader, TensorDataset

        sequences = np.asarray(sequences, dtype=np.float32)
        labels = np.asarray(labels, dtype=np.float32)

        if len(sequences) == 0:
            return {"train_loss": [], "val_loss": []}

        if random_state is not None:
            torch.manual_seed(random_state)

        # Temporal split
        n_val = max(1, int(len(sequences) * val_frac))
        n_train = len(sequences) - n_val

        X_train = torch.from_numpy(sequences[:n_train])
        y_train = torch.from_numpy(labels[:n_train]).unsqueeze(-1)
        X_val = torch.from_numpy(sequences[n_train:])
        y_val = torch.from_numpy(labels[n_train:]).unsqueeze(-1)

        train_ds = TensorDataset(X_train, y_train)
        train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)

        optimizer = torch.optim.Adam(self._net.parameters(), lr=self._config.learning_rate)
        criterion = nn.BCEWithLogitsLoss()

        best_val_loss = float("inf")
        patience_counter = 0
        best_state: dict | None = None
        history: dict[str, list[float]] = {"train_loss": [], "val_loss": []}

        for epoch in range(self._config.n_epochs):
            # --- train ---
            self._net.train()
            epoch_loss = 0.0
            n_batches = 0
            for xb, yb in train_loader:
                optimizer.zero_grad()
                logits, _ = self._net(xb)
                loss = criterion(logits, yb)
                loss.backward()
                optimizer.step()
                epoch_loss += loss.item()
                n_batches += 1
            avg_train = epoch_loss / max(n_batches, 1)

            # --- val ---
            self._net.eval()
            with torch.no_grad():
                val_logits, _ = self._net(X_val)
                val_loss = criterion(val_logits, y_val).item()

            history["train_loss"].append(avg_train)
            history["val_loss"].append(val_loss)

            if val_loss < best_val_loss:
                best_val_loss = val_loss
                patience_counter = 0
                best_state = {k: v.clone() for k, v in self._net.state_dict().items()}
            else:
                patience_counter += 1

            if (epoch + 1) % 10 == 0:
                logger.info(
                    "LSTMSports epoch %d/%d: train=%.4f val=%.4f",
                    epoch + 1,
                    self._config.n_epochs,
                    avg_train,
                    val_loss,
                )

            if patience_counter >= patience:
                logger.info(
                    "LSTMSports early stop at epoch %d (patience=%d)",
                    epoch + 1,
                    patience,
                )
                break

        if best_state is not None:
            self._net.load_state_dict(best_state)

        self._fitted = True
        return history

    # ----- inference -------------------------------------------------------

    def predict_proba(self, sequences: np.ndarray) -> np.ndarray:
        """Return win probability for each sequence.

        Args:
            sequences: (N, seq_length, input_dim) float array.

        Returns:
            (N,) array of probabilities in [0, 1].
        """
        sequences = np.asarray(sequences, dtype=np.float32)
        if len(sequences) == 0:
            return np.array([], dtype=np.float32)

        self._net.eval()
        with torch.no_grad():
            x = torch.from_numpy(sequences)
            logits, _ = self._net(x)
            probs = torch.sigmoid(logits).squeeze(-1).numpy()
        return np.asarray(probs, dtype=np.float64)

    def predict_single(self, sequence: np.ndarray) -> float:
        """Predict probability for a single sequence.

        Args:
            sequence: (seq_length, input_dim) float array.

        Returns:
            Scalar probability in [0, 1].
        """
        seq = np.asarray(sequence, dtype=np.float32)
        if seq.ndim == 2:
            seq = seq[np.newaxis, ...]  # (1, seq_len, dim)
        probs = self.predict_proba(seq)
        return float(probs[0])

    def extract_hidden(self, sequences: np.ndarray) -> np.ndarray:
        """Extract the final hidden state as a feature vector.

        Useful as input to downstream models (e.g. XGBoost ensembles).

        Args:
            sequences: (N, seq_length, input_dim) float array.

        Returns:
            (N, effective_hidden_dim) array.  ``effective_hidden_dim`` is
            ``hidden_dim * 2`` when ``bidirectional=True``, else ``hidden_dim``.
        """
        sequences = np.asarray(sequences, dtype=np.float32)
        if len(sequences) == 0:
            return np.empty((0, self._net.effective_hidden), dtype=np.float32)

        self._net.eval()
        with torch.no_grad():
            x = torch.from_numpy(sequences)
            _, hidden = self._net(x)
            return np.asarray(hidden.numpy().astype(np.float64))

    # ----- data helpers ----------------------------------------------------

    def prepare_sequences(
        self,
        games_df: pd.DataFrame,
        feature_cols: list[str],
        seq_length: int | None = None,
        team_col: str = "team_id",
        label_col: str = "win",
    ) -> tuple[np.ndarray, np.ndarray]:
        """Convert a game-by-game DataFrame into sliding-window sequences.

        Groups by ``team_col``, sorts by index order, and creates windows of
        ``seq_length`` consecutive games.  The label for each window is the
        outcome of the *next* game after the window.

        Args:
            games_df: DataFrame with one row per team-game. Must contain
                ``feature_cols``, ``team_col``, and ``label_col``.
            feature_cols: Column names for input features.
            seq_length: Window length (defaults to ``config.seq_length``).
            team_col: Column that identifies the team.
            label_col: Column with binary outcome (0/1).

        Returns:
            (sequences, labels) where sequences is (N, seq_length, n_features)
            and labels is (N,) int.
        """
        sl = seq_length if seq_length is not None else self._config.seq_length
        all_seqs: list[np.ndarray] = []
        all_labels: list[int] = []

        for _, team_games in games_df.groupby(team_col):
            feats = team_games[feature_cols].values.astype(np.float32)
            wins = team_games[label_col].values.astype(int)

            if len(feats) <= sl:
                continue

            for i in range(sl, len(feats)):
                window = feats[i - sl : i]
                all_seqs.append(window)
                all_labels.append(int(wins[i]))

        if not all_seqs:
            n_features = len(feature_cols)
            return (
                np.empty((0, sl, n_features), dtype=np.float32),
                np.empty((0,), dtype=np.int64),
            )

        return (
            np.array(all_seqs, dtype=np.float32),
            np.array(all_labels, dtype=np.int64),
        )

    # ----- persistence -----------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save model weights and config to a directory."""
        _check_torch()
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        meta = self._config.to_dict()
        meta["fitted"] = self._fitted

        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._net.state_dict(), save_dir / "lstm_sports.pt", meta, save_dir / "config.json"
        )
        logger.info("LSTMSportsModel saved to %s", save_dir)

    @classmethod
    def load(cls, path: str | Path) -> LSTMSportsModel:
        """Load model from a directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "lstm_sports.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"lstm_sports checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and lstm_sports.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        fitted = meta.pop("fitted", True)
        config = LSTMSportsConfig.from_dict(meta)
        model = cls(config=config)
        model._net.load_state_dict(
            torch.load(weights_path, weights_only=True),
        )
        model._fitted = fitted
        return model
