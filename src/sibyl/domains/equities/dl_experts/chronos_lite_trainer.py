"""ChronosLite trainer for equities — regression head, MSE loss.

Ported from ``crypto/chronos_lite.py`` (combined model + trainer file)
with one major simplification: the equities panel already contains
engineered features, so we skip the OHLCV → returns transformation that
the crypto version does in ``_build_ohlcv_returns``.

The architecture is a small transformer encoder over the feature
sequence — this gives the stacker a vanilla-attention prior distinct
from PatchTST's channel-independent patches and TFT's LSTM-then-attention
hybrid.

Architecture: Linear feature tokenizer → sinusoidal positional encoding
→ TransformerEncoder (2 layers, d_model=64, 4 heads, GELU) → mean-pool
over time → linear regression head.

Differences from crypto:

1. Linear scalar head, no sigmoid.
2. ``nn.MSELoss``.
3. Cross-sectional panel sequencing (no OHLCV preprocessing).
4. ``input_dim`` (n features) replaces ``n_channels`` (5 OHLCV channels).

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import logging
import math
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
        msg = "ChronosLiteEquitiesTrainer requires PyTorch. pip install 'sibyl[deep]'"
        raise ImportError(msg)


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
        self.register_buffer("pe", pe.unsqueeze(0))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return x + self.pe[:, : x.size(1)]  # type: ignore[index, no-any-return]


class _ChronosLiteRegressionNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Linear tokenizer → PE → TransformerEncoder → mean-pool → linear head."""

    def __init__(
        self,
        input_dim: int,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dim_ff: int = 128,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.tokenizer = nn.Linear(input_dim, d_model)
        self.pos_enc = _SinusoidalPE(d_model)
        encoder_layer = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=n_heads,
            dim_feedforward=dim_ff,
            dropout=dropout,
            batch_first=True,
            activation="gelu",
        )
        self.encoder = nn.TransformerEncoder(encoder_layer, num_layers=n_layers)
        self.norm = nn.LayerNorm(d_model)
        self.head = nn.Linear(d_model, 1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.tokenizer(x)
        h = self.pos_enc(h)
        h = self.encoder(h)
        h = self.norm(h)
        h = h.mean(dim=1)
        out: torch.Tensor = self.head(h)
        return out


class ChronosLiteEquitiesModel:
    """ChronosLite equities expert — feature-panel transformer."""

    def __init__(
        self,
        input_dim: int,
        lookback: int = 60,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dim_ff: int = 128,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self.lookback = lookback
        self.d_model = d_model
        self.n_heads = n_heads
        self.n_layers = n_layers
        self.dim_ff = dim_ff
        self.dropout = dropout

        self._net = _ChronosLiteRegressionNetwork(
            input_dim=input_dim,
            d_model=d_model,
            n_heads=n_heads,
            n_layers=n_layers,
            dim_ff=dim_ff,
            dropout=dropout,
        )
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict(self, sequences: np.ndarray) -> np.ndarray:
        _check_torch()
        if not self._fitted:
            msg = "ChronosLiteEquitiesModel has not been trained. Call train() first."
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
            "d_model": self.d_model,
            "n_heads": self.n_heads,
            "n_layers": self.n_layers,
            "dim_ff": self.dim_ff,
            "dropout": self.dropout,
        }

    @classmethod
    def from_checkpoint(
        cls,
        state_dict: dict[str, Any],
        config: dict[str, Any],
    ) -> ChronosLiteEquitiesModel:
        _check_torch()
        arch = config.get("architecture", config)
        model = cls(
            input_dim=arch["input_dim"],
            lookback=arch["lookback"],
            d_model=arch.get("d_model", 64),
            n_heads=arch.get("n_heads", 4),
            n_layers=arch.get("n_layers", 2),
            dim_ff=arch.get("dim_ff", 128),
            dropout=arch.get("dropout", 0.1),
        )
        model._net.load_state_dict(state_dict)
        model._fitted = True
        return model


class ChronosLiteEquitiesTrainer:
    """Train a :class:`ChronosLiteEquitiesModel` on a cross-sectional panel."""

    def train(
        self,
        panel_df: pd.DataFrame,
        feature_cols: list[str],
        *,
        config: EquitiesDLExpertConfig | None = None,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dim_ff: int = 128,
        dropout: float = 0.1,
        label_col: str | None = None,
    ) -> ChronosLiteEquitiesModel:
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

        with log_timing(logger, "chronos_lite_eq_sequence_build"):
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

        model = ChronosLiteEquitiesModel(
            input_dim=len(feature_cols),
            lookback=cfg.lookback,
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
                    model._net(X_train_t[:1].to(device))
            except RuntimeError:
                logger.warning("GPU forward pass failed; falling back to CPU")
                device = torch.device("cpu")
                model._net.to(device)
        logger.info("ChronosLiteEquities training on %s", device)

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
            expert_name="ChronosLiteEquities",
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
            "ChronosLiteEquities training complete: "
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
        model: ChronosLiteEquitiesModel,
        path: str | Path,
        *,
        training_config: EquitiesDLExpertConfig | None = None,
    ) -> None:
        if not model.is_fitted:
            msg = "Cannot persist an unfitted ChronosLiteEquitiesModel"
            raise RuntimeError(msg)

        config: dict[str, Any] = {
            "expert": "chronos_lite",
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
