"""TFT trainer for equities — regression head, MSE loss.

Ported from ``crypto/tft_model.py`` + ``crypto/tft_trainer.py`` with three
changes (matching the PatchTST port):

1. Output head is a single linear scalar (no sigmoid).
2. Loss is ``nn.MSELoss``.
3. Cross-sectional panel sequencing via shared utilities.

Drops the V2 multi-horizon/quantile/variable-selection branches from the
crypto reference — equities v1 of TFT is single-horizon regression only.
The variable-selection-network can be added back as a follow-up for
interpretability if needed.

Architecture: input projection → 2-layer LSTM → multi-head attention →
last-timestep output head.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.equities.dl_experts._shared import (
    EquitiesDLExpertConfig,
    build_cross_sectional_sequences,
    compute_forward_return_labels,
    rank_ic,
    run_regression_training_loop,
    save_expert_checkpoint,
    temporal_train_val_split,
)
from sibyl.learning.device import get_device
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]


_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        msg = "TFTEquitiesTrainer requires PyTorch. pip install 'sibyl[deep]'"
        raise ImportError(msg)


class _TFTRegressionNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Input proj → LSTM → attention → linear regression head.

    Differs from ``crypto.tft_model._TFTNetwork`` in two ways:
    the output head is a linear scalar (no sigmoid), and V2 branches
    (variable selection / multi-horizon / quantiles) are removed.
    """

    def __init__(
        self,
        input_dim: int,
        hidden_dim: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.input_proj = nn.Linear(input_dim, hidden_dim)
        self.lstm = nn.LSTM(
            hidden_dim,
            hidden_dim,
            num_layers=n_layers,
            batch_first=True,
            dropout=dropout if n_layers > 1 else 0.0,
        )
        self.attention = nn.MultiheadAttention(
            hidden_dim,
            n_heads,
            dropout=dropout,
            batch_first=True,
        )
        self.norm = nn.LayerNorm(hidden_dim)
        self.head = nn.Sequential(
            nn.Linear(hidden_dim, hidden_dim // 2),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_dim // 2, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """``(B, L, F) -> (B, 1)`` predicted forward return."""
        h = self.input_proj(x)
        lstm_out, _ = self.lstm(h)
        attn_out, _ = self.attention(lstm_out, lstm_out, lstm_out)
        attn_out = self.norm(lstm_out + attn_out)
        last = attn_out[:, -1, :]
        out: torch.Tensor = self.head(last)
        return out


class TFTEquitiesModel:
    """Temporal Fusion Transformer equities expert (single-horizon regression)."""

    def __init__(
        self,
        input_dim: int,
        lookback: int = 60,
        hidden_dim: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self.lookback = lookback
        self.hidden_dim = hidden_dim
        self.n_heads = n_heads
        self.n_layers = n_layers
        self.dropout = dropout

        self._net = _TFTRegressionNetwork(
            input_dim=input_dim,
            hidden_dim=hidden_dim,
            n_heads=n_heads,
            n_layers=n_layers,
            dropout=dropout,
        )
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict(self, sequences: np.ndarray) -> np.ndarray:
        _check_torch()
        if not self._fitted:
            msg = "TFTEquitiesModel has not been trained. Call train() first."
            raise RuntimeError(msg)

        single = sequences.ndim == 2
        if single:
            sequences = sequences[np.newaxis, ...]

        self._net.eval()
        with torch.no_grad():
            x = torch.from_numpy(sequences.astype(np.float32))
            x = torch.nan_to_num(x, nan=0.0)
            preds = self._net(x).squeeze(-1).cpu().numpy()
        return float(preds[0]) if single else preds  # type: ignore[return-value]

    def architecture_config(self) -> dict[str, Any]:
        return {
            "input_dim": self.input_dim,
            "lookback": self.lookback,
            "hidden_dim": self.hidden_dim,
            "n_heads": self.n_heads,
            "n_layers": self.n_layers,
            "dropout": self.dropout,
        }

    @classmethod
    def from_checkpoint(
        cls,
        state_dict: dict[str, Any],
        config: dict[str, Any],
    ) -> TFTEquitiesModel:
        _check_torch()
        arch = config.get("architecture", config)
        model = cls(
            input_dim=arch["input_dim"],
            lookback=arch["lookback"],
            hidden_dim=arch.get("hidden_dim", 64),
            n_heads=arch.get("n_heads", 4),
            n_layers=arch.get("n_layers", 2),
            dropout=arch.get("dropout", 0.1),
        )
        model._net.load_state_dict(state_dict)
        model._fitted = True
        return model


class TFTEquitiesTrainer:
    """Train a :class:`TFTEquitiesModel` on a cross-sectional equities panel."""

    def train(
        self,
        panel_df: pd.DataFrame,
        feature_cols: list[str],
        *,
        config: EquitiesDLExpertConfig | None = None,
        hidden_dim: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dropout: float = 0.1,
        label_col: str | None = None,
    ) -> TFTEquitiesModel:
        _check_torch()
        cfg = config or EquitiesDLExpertConfig()
        torch.manual_seed(cfg.random_state)

        if label_col is None:
            label_col = f"_fwd_ret_{cfg.horizon_days}d"
            panel_df = panel_df.copy()
            panel_df[label_col] = compute_forward_return_labels(
                panel_df,
                horizon_days=cfg.horizon_days,
            )

        with log_timing(logger, "tft_eq_sequence_build"):
            X_seq, y_seq, group_ids = build_cross_sectional_sequences(
                panel_df,
                feature_cols=feature_cols,
                label_col=label_col,
                lookback=cfg.lookback,
            )

        if len(X_seq) < 10:
            msg = (
                f"Only {len(X_seq)} sequences (need >= 10). Need at least "
                f"{cfg.lookback + 10} per-ticker rows of contiguous history."
            )
            raise ValueError(msg)

        (X_train, y_train, _), (X_val, y_val, _) = temporal_train_val_split(
            X_seq,
            y_seq,
            group_ids,
            val_frac=cfg.val_frac,
        )
        if len(X_val) == 0:
            msg = "temporal split produced empty val set; need >= 2 distinct as_of dates"
            raise ValueError(msg)

        device = get_device()

        X_train_t = torch.nan_to_num(torch.from_numpy(X_train.astype(np.float32)), nan=0.0)
        y_train_t = torch.from_numpy(y_train.astype(np.float32))
        X_val_t = torch.nan_to_num(torch.from_numpy(X_val.astype(np.float32)), nan=0.0)
        y_val_t = torch.from_numpy(y_val.astype(np.float32))

        model = TFTEquitiesModel(
            input_dim=len(feature_cols),
            lookback=cfg.lookback,
            hidden_dim=hidden_dim,
            n_heads=n_heads,
            n_layers=n_layers,
            dropout=dropout,
        )

        if device.type in ("cuda", "mps"):
            try:
                model._net.to(device)
                with torch.no_grad():
                    model._net(X_train_t[:1].to(device))
            except RuntimeError:
                logger.warning("GPU forward pass failed; falling back to CPU")
                device = torch.device("cpu")
                model._net.to(device)
        logger.info("TFTEquities training on %s", device)

        X_train_t = X_train_t.to(device)
        y_train_t = y_train_t.to(device)
        X_val_t = X_val_t.to(device)
        y_val_t = y_val_t.to(device)

        best_val_loss, final_epoch, best_state = run_regression_training_loop(
            model._net,
            X_train_t,
            y_train_t,
            X_val_t,
            y_val_t,
            n_epochs=cfg.n_epochs,
            patience=cfg.patience,
            batch_size=cfg.batch_size,
            lr=cfg.lr,
            expert_name="TFTEquities",
        )
        if best_state:
            model._net.load_state_dict(best_state)
        model._fitted = True

        model._net.eval()
        with torch.no_grad():
            val_preds = model._net(X_val_t).squeeze(-1).cpu().numpy()
        val_rank_ic = rank_ic(val_preds, y_val)

        model._net.to("cpu")

        logger.info(
            "TFTEquities training complete: "
            "train_seq=%d val_seq=%d epochs=%d val_mse=%.6f val_rank_ic=%.4f",
            len(X_train),
            len(X_val),
            final_epoch,
            best_val_loss,
            val_rank_ic,
        )
        return model

    @staticmethod
    def persist(
        model: TFTEquitiesModel,
        path: str | Path,
        *,
        training_config: EquitiesDLExpertConfig | None = None,
    ) -> None:
        if not model.is_fitted:
            msg = "Cannot persist an unfitted TFTEquitiesModel"
            raise RuntimeError(msg)

        config: dict[str, Any] = {
            "expert": "tft",
            "fitted": True,
            "architecture": model.architecture_config(),
        }
        if training_config is not None:
            config["training"] = asdict(training_config)

        save_expert_checkpoint(
            state_dict={k: v.cpu() for k, v in model._net.state_dict().items()},
            config=config,
            path=path,
        )
