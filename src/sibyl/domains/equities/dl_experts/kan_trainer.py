"""KAN (Kolmogorov-Arnold Network) trainer for equities — regression head, MSE loss.

Ported from ``crypto/kan_model.py`` + ``crypto/kan_trainer.py``. The
Kolmogorov-Arnold representation theorem motivates replacing fixed
activations with learnable B-spline functions on each edge — giving the
stacker a function-decomposition prior orthogonal to attention/SSM/CNN
inductive biases.

The architecture flattens ``(B, L, F) -> (B, L*F)`` then passes through
a stack of KANLinear layers (B-spline basis + residual SiLU) and a final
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
        msg = "KANEquitiesTrainer requires PyTorch. pip install 'sibyl[deep]'"
        raise ImportError(msg)


class _KANLinear(_BaseModule):  # type: ignore[valid-type, misc]
    """Single KAN layer: B-spline basis + learnable coefficients + residual SiLU.

    Mirrors ``crypto.kan_model._KANLinear``.  Cox-de Boor recursion for
    B-spline basis evaluation; residual SiLU stabilizes early training.
    """

    def __init__(
        self,
        in_features: int,
        out_features: int,
        grid_size: int = 5,
        spline_order: int = 3,
    ) -> None:
        super().__init__()
        self.in_features = in_features
        self.out_features = out_features
        self.grid_size = grid_size
        self.spline_order = spline_order

        n_bases = grid_size + spline_order
        self.n_bases = n_bases

        h_step = 2.0 / grid_size
        grid = torch.linspace(
            -1.0 - spline_order * h_step,
            1.0 + spline_order * h_step,
            grid_size + 2 * spline_order + 1,
        )
        self.register_buffer("grid", grid)

        self.spline_weight = nn.Parameter(
            torch.randn(out_features, in_features, n_bases) * 0.1,
        )
        self.residual_weight = nn.Parameter(
            torch.randn(out_features, in_features) * (1.0 / in_features**0.5),
        )

    def _b_spline_basis(self, x: torch.Tensor) -> torch.Tensor:
        x = x.clamp(-1.0, 1.0).unsqueeze(-1)
        grid = self.grid
        n_intervals = len(grid) - 1
        bases = ((x >= grid[:-1]) & (x < grid[1:])).float()

        for k in range(1, self.spline_order + 1):
            left_num = x - grid[: n_intervals - k]
            left_den = grid[k:n_intervals] - grid[: n_intervals - k]
            left_den = left_den.clamp(min=1e-8)
            left = left_num / left_den * bases[..., :-1]

            right_num = grid[k + 1 : n_intervals + 1] - x
            right_den = grid[k + 1 : n_intervals + 1] - grid[1 : n_intervals - k + 1]
            right_den = right_den.clamp(min=1e-8)
            right = right_num / right_den * bases[..., 1:]

            bases = left + right
        return bases  # type: ignore[no-any-return]

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        bases = self._b_spline_basis(x)
        spline_out = torch.einsum("...ib,oib->...o", bases, self.spline_weight)
        residual_out = torch_F.silu(x) @ self.residual_weight.t()
        return spline_out + residual_out  # type: ignore[no-any-return]


class _KANRegressionNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Flatten ``(B, L, F) -> (B, L*F)`` → KANLinear stack → linear head."""

    def __init__(
        self,
        input_dim: int,
        lookback: int = 60,
        grid_size: int = 5,
        spline_order: int = 3,
        hidden_dims: list[int] | None = None,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.input_dim = input_dim
        self.lookback = lookback
        if hidden_dims is None:
            hidden_dims = [64, 32]

        flat_dim = lookback * input_dim
        layers: list[nn.Module] = []
        prev_dim = flat_dim
        for h_dim in hidden_dims:
            layers.append(
                _KANLinear(prev_dim, h_dim, grid_size=grid_size, spline_order=spline_order),
            )
            layers.append(nn.LayerNorm(h_dim))
            layers.append(nn.Dropout(dropout))
            prev_dim = h_dim
        self.kan_layers = nn.Sequential(*layers)
        self.head = nn.Linear(prev_dim, 1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        batch = x.shape[0]
        x = x.reshape(batch, -1)
        x = self.kan_layers(x)
        out: torch.Tensor = self.head(x)
        return out


class KANEquitiesModel:
    """KAN equities expert — Kolmogorov-Arnold representation."""

    def __init__(
        self,
        input_dim: int,
        lookback: int = 60,
        grid_size: int = 5,
        spline_order: int = 3,
        hidden_dims: list[int] | None = None,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self.lookback = lookback
        self.grid_size = grid_size
        self.spline_order = spline_order
        self.hidden_dims = hidden_dims or [64, 32]
        self.dropout = dropout

        self._net = _KANRegressionNetwork(
            input_dim=input_dim,
            lookback=lookback,
            grid_size=grid_size,
            spline_order=spline_order,
            hidden_dims=self.hidden_dims,
            dropout=dropout,
        )
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict(self, sequences: np.ndarray) -> np.ndarray:
        _check_torch()
        if not self._fitted:
            msg = "KANEquitiesModel has not been trained. Call train() first."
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
            "grid_size": self.grid_size,
            "spline_order": self.spline_order,
            "hidden_dims": self.hidden_dims,
            "dropout": self.dropout,
        }

    @classmethod
    def from_checkpoint(
        cls,
        state_dict: dict[str, Any],
        config: dict[str, Any],
    ) -> KANEquitiesModel:
        _check_torch()
        arch = config.get("architecture", config)
        model = cls(
            input_dim=arch["input_dim"],
            lookback=arch["lookback"],
            grid_size=arch.get("grid_size", 5),
            spline_order=arch.get("spline_order", 3),
            hidden_dims=arch.get("hidden_dims", [64, 32]),
            dropout=arch.get("dropout", 0.1),
        )
        model._net.load_state_dict(state_dict)
        model._fitted = True
        return model


class KANEquitiesTrainer:
    """Train a :class:`KANEquitiesModel` on a cross-sectional equities panel."""

    def train(
        self,
        panel_df: pd.DataFrame,
        feature_cols: list[str],
        *,
        config: EquitiesDLExpertConfig | None = None,
        grid_size: int = 5,
        spline_order: int = 3,
        hidden_dims: list[int] | None = None,
        dropout: float = 0.1,
        label_col: str | None = None,
    ) -> KANEquitiesModel:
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

        with log_timing(logger, "kan_eq_sequence_build"):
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

        model = KANEquitiesModel(
            input_dim=len(feature_cols),
            lookback=cfg.lookback,
            grid_size=grid_size,
            spline_order=spline_order,
            hidden_dims=hidden_dims,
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
        logger.info("KANEquities training on %s", device)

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
            expert_name="KANEquities",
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
            "KANEquities training complete: "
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
        model: KANEquitiesModel,
        path: str | Path,
        *,
        training_config: EquitiesDLExpertConfig | None = None,
    ) -> None:
        if not model.is_fitted:
            msg = "Cannot persist an unfitted KANEquitiesModel"
            raise RuntimeError(msg)

        config: dict[str, Any] = {
            "expert": "kan",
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
