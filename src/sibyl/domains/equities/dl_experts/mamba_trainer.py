"""Mamba (selective state-space) trainer for equities — regression head, MSE loss.

Ported from ``crypto/mamba_model.py`` + ``crypto/mamba_trainer.py``. The
selective state-space mechanism (Gu & Dao 2024) provides a non-attention
alternative to TFT/PatchTST/ChronosLite, giving the stacker an
inductive-bias-diverse signal source.

Architecture: input projection → stack of MambaBlocks (Conv1d → SSM scan
→ output gate → residual + LayerNorm) → mean-pool over sequence →
linear regression head.

Differences from crypto:

1. Linear scalar head, no sigmoid.
2. ``nn.MSELoss``.
3. Cross-sectional panel sequencing.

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
    import torch.nn.functional as torch_F
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    torch_F = None  # type: ignore[assignment]


_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        msg = "MambaEquitiesTrainer requires PyTorch. pip install 'sibyl[deep]'"
        raise ImportError(msg)


class _MambaBlock(_BaseModule):  # type: ignore[valid-type, misc]
    """Single Mamba block: ``Conv1d → SSM scan → output gate``.

    Mirrors ``crypto.mamba_model._MambaBlock`` exactly — the SSM scan is
    domain-agnostic and nothing about the equities use-case warrants
    altering it.
    """

    def __init__(
        self,
        d_model: int,
        d_inner: int,
        d_state: int = 16,
        conv_kernel: int = 4,
        dt_rank: int | None = None,
    ) -> None:
        super().__init__()
        self.d_inner = d_inner
        self.d_state = d_state
        self.dt_rank = dt_rank or max(1, d_model // 16)

        self.in_proj = nn.Linear(d_model, 2 * d_inner, bias=False)
        self.conv1d = nn.Conv1d(
            d_inner,
            d_inner,
            kernel_size=conv_kernel,
            groups=d_inner,
            padding=conv_kernel - 1,
        )
        self.x_proj = nn.Linear(d_inner, self.dt_rank + 2 * d_state, bias=False)
        self.dt_proj = nn.Linear(self.dt_rank, d_inner, bias=True)

        a_init = torch.arange(1, d_state + 1, dtype=torch.float32).unsqueeze(0).expand(d_inner, -1)
        self.A_log = nn.Parameter(torch.log(a_init))
        self.D = nn.Parameter(torch.ones(d_inner))
        self.out_proj = nn.Linear(d_inner, d_model, bias=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        _, length, _ = x.shape
        xz = self.in_proj(x)
        x_branch, z = xz.chunk(2, dim=-1)

        x_conv = x_branch.transpose(1, 2)
        x_conv = self.conv1d(x_conv)[:, :, :length]
        x_conv = x_conv.transpose(1, 2)
        x_branch = torch_F.silu(x_conv)

        x_ssm = self.x_proj(x_branch)
        dt, b_param, c_param = x_ssm.split(
            [self.dt_rank, self.d_state, self.d_state],
            dim=-1,
        )
        dt = torch_F.softplus(self.dt_proj(dt))
        a_mat = -torch.exp(self.A_log)

        y = self._ssm_scan(x_branch, dt, a_mat, b_param, c_param)
        y = y + self.D.unsqueeze(0).unsqueeze(0) * x_branch
        y = y * torch_F.silu(z)

        out: torch.Tensor = self.out_proj(y)
        return out

    def _ssm_scan(
        self,
        x: torch.Tensor,
        dt: torch.Tensor,
        a_mat: torch.Tensor,
        b_param: torch.Tensor,
        c_param: torch.Tensor,
    ) -> torch.Tensor:
        batch, seq_len, d_inner = x.shape
        d_state = a_mat.shape[1]

        dt_a = dt.unsqueeze(-1) * a_mat.unsqueeze(0).unsqueeze(0)
        a_bar = torch.exp(dt_a)
        b_bar = dt.unsqueeze(-1) * b_param.unsqueeze(2) * x.unsqueeze(-1)

        h = torch.zeros(batch, d_inner, d_state, device=x.device, dtype=x.dtype)
        ys = []
        for t in range(seq_len):
            h = a_bar[:, t] * h + b_bar[:, t]
            y_t = (h * c_param[:, t].unsqueeze(1)).sum(dim=-1)
            ys.append(y_t)
        return torch.stack(ys, dim=1)


class _MambaRegressionNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Stack of Mamba blocks → mean-pool → linear regression head."""

    def __init__(
        self,
        input_dim: int,
        d_model: int = 64,
        d_inner: int = 128,
        d_state: int = 16,
        n_layers: int = 4,
        conv_kernel: int = 4,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.input_proj = nn.Linear(input_dim, d_model)
        self.layers = nn.ModuleList(
            [_MambaBlock(d_model, d_inner, d_state, conv_kernel) for _ in range(n_layers)]
        )
        self.norms = nn.ModuleList([nn.LayerNorm(d_model) for _ in range(n_layers)])
        self.dropout = nn.Dropout(dropout)
        self.head = nn.Sequential(
            nn.Linear(d_model, d_model // 2),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(d_model // 2, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = self.input_proj(x)
        for layer, norm in zip(self.layers, self.norms, strict=False):
            residual = x
            x = norm(x)
            x = layer(x)
            x = self.dropout(x) + residual
        x = x.mean(dim=1)
        out: torch.Tensor = self.head(x)
        return out


class MambaEquitiesModel:
    """Mamba selective state-space equities expert."""

    def __init__(
        self,
        input_dim: int,
        lookback: int = 60,
        d_model: int = 64,
        d_inner: int = 128,
        d_state: int = 16,
        n_layers: int = 4,
        conv_kernel: int = 4,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self.lookback = lookback
        self.d_model = d_model
        self.d_inner = d_inner
        self.d_state = d_state
        self.n_layers = n_layers
        self.conv_kernel = conv_kernel
        self.dropout = dropout

        self._net = _MambaRegressionNetwork(
            input_dim=input_dim,
            d_model=d_model,
            d_inner=d_inner,
            d_state=d_state,
            n_layers=n_layers,
            conv_kernel=conv_kernel,
            dropout=dropout,
        )
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict(self, sequences: np.ndarray) -> np.ndarray:
        _check_torch()
        if not self._fitted:
            msg = "MambaEquitiesModel has not been trained. Call train() first."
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
            "d_inner": self.d_inner,
            "d_state": self.d_state,
            "n_layers": self.n_layers,
            "conv_kernel": self.conv_kernel,
            "dropout": self.dropout,
        }

    @classmethod
    def from_checkpoint(
        cls,
        state_dict: dict[str, Any],
        config: dict[str, Any],
    ) -> MambaEquitiesModel:
        _check_torch()
        arch = config.get("architecture", config)
        model = cls(
            input_dim=arch["input_dim"],
            lookback=arch["lookback"],
            d_model=arch.get("d_model", 64),
            d_inner=arch.get("d_inner", 128),
            d_state=arch.get("d_state", 16),
            n_layers=arch.get("n_layers", 4),
            conv_kernel=arch.get("conv_kernel", 4),
            dropout=arch.get("dropout", 0.1),
        )
        model._net.load_state_dict(state_dict)
        model._fitted = True
        return model


class MambaEquitiesTrainer:
    """Train a :class:`MambaEquitiesModel` on a cross-sectional equities panel."""

    def train(
        self,
        panel_df: pd.DataFrame,
        feature_cols: list[str],
        *,
        config: EquitiesDLExpertConfig | None = None,
        d_model: int = 64,
        d_inner: int = 128,
        d_state: int = 16,
        n_layers: int = 4,
        conv_kernel: int = 4,
        dropout: float = 0.1,
        label_col: str | None = None,
    ) -> MambaEquitiesModel:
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

        with log_timing(logger, "mamba_eq_sequence_build"):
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

        model = MambaEquitiesModel(
            input_dim=len(feature_cols),
            lookback=cfg.lookback,
            d_model=d_model,
            d_inner=d_inner,
            d_state=d_state,
            n_layers=n_layers,
            conv_kernel=conv_kernel,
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
        logger.info("MambaEquities training on %s", device)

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
            expert_name="MambaEquities",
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
            "MambaEquities training complete: "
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
        model: MambaEquitiesModel,
        path: str | Path,
        *,
        training_config: EquitiesDLExpertConfig | None = None,
    ) -> None:
        if not model.is_fitted:
            msg = "Cannot persist an unfitted MambaEquitiesModel"
            raise RuntimeError(msg)

        config: dict[str, Any] = {
            "expert": "mamba",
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
