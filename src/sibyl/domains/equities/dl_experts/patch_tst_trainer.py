"""PatchTST trainer for equities — regression head, MSE loss.

Ported from ``crypto/patch_tst_trainer.py`` with three changes:

1. The output head is a single linear scalar (no sigmoid). Equities targets
   are continuous 21d forward returns, not binary up/down probabilities.
2. The loss is ``nn.MSELoss``. The expert outputs predicted forward returns
   in v7's continuous-score units; cross-sectional ranking happens
   downstream via the :class:`EquitiesDLStacker`.
3. Sequences are built per-ticker over a cross-sectional panel (see
   ``_shared.build_cross_sectional_sequences``), not from a single
   contiguous time series.

Architecture (channel-independent patches → Transformer encoder → linear
head) is identical in spirit to Nie et al. 2023 "A Time Series is Worth
64 Words"; the network is duplicated locally rather than imported from
the crypto package to keep equities decoupled from crypto's iteration
cadence.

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
    import torch.nn.functional as torch_F
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    torch_F = None  # type: ignore[assignment]


_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        msg = "PatchTSTEquitiesTrainer requires PyTorch. pip install 'sibyl[deep]'"
        raise ImportError(msg)


class _PatchTSTRegressionNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Channel-independent patch embedding → Transformer encoder → linear head.

    Differs from ``crypto.patch_tst_model._PatchTSTNetwork`` only in the
    output head: a single linear scalar, no sigmoid.
    """

    def __init__(
        self,
        input_dim: int,
        lookback: int = 60,
        patch_size: int = 6,
        d_model: int = 32,
        n_heads: int = 4,
        n_layers: int = 3,
        d_ff: int = 64,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.input_dim = input_dim
        self.patch_size = patch_size
        self.d_model = d_model

        self.n_patches = math.ceil(lookback / patch_size)
        self.padded_len = self.n_patches * patch_size

        self.patch_embed = nn.Linear(patch_size, d_model)
        self.pos_embed = nn.Parameter(torch.zeros(1, self.n_patches, d_model))
        nn.init.trunc_normal_(self.pos_embed, std=0.02)

        encoder_layer = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=n_heads,
            dim_feedforward=d_ff,
            dropout=dropout,
            batch_first=True,
            activation="gelu",
        )
        self.encoder = nn.TransformerEncoder(encoder_layer, num_layers=n_layers)

        self.head = nn.Sequential(
            nn.Linear(input_dim * d_model, d_model),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(d_model, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass: ``(B, L, F) -> (B, 1)`` predicted forward return."""
        batch, length, n_feat = x.shape

        if length < self.padded_len:
            x = torch_F.pad(x, (0, 0, 0, self.padded_len - length))

        x = x.transpose(1, 2)
        x = x.reshape(batch * n_feat, self.n_patches, self.patch_size)
        x = self.patch_embed(x) + self.pos_embed
        x = self.encoder(x)
        x = x.mean(dim=1)
        x = x.reshape(batch, -1)
        out: torch.Tensor = self.head(x)
        return out


class PatchTSTEquitiesModel:
    """PatchTST equities expert — predicts continuous 21d forward return.

    Output is *not* a probability. The stacker treats this as one of several
    rank-IC inputs and combines via a softmax-normalized weight vector.
    """

    def __init__(
        self,
        input_dim: int,
        lookback: int = 60,
        patch_size: int = 6,
        d_model: int = 32,
        n_heads: int = 4,
        n_layers: int = 3,
        d_ff: int = 64,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self.lookback = lookback
        self.patch_size = patch_size
        self.d_model = d_model
        self.n_heads = n_heads
        self.n_layers = n_layers
        self.d_ff = d_ff
        self.dropout = dropout

        self._net = _PatchTSTRegressionNetwork(
            input_dim=input_dim,
            lookback=lookback,
            patch_size=patch_size,
            d_model=d_model,
            n_heads=n_heads,
            n_layers=n_layers,
            d_ff=d_ff,
            dropout=dropout,
        )
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict(self, sequences: np.ndarray) -> np.ndarray:
        """Predict forward returns for a batch of sequences.

        Args:
            sequences: ``(batch, lookback, n_features)`` array of feature
                sequences. Single-sample input ``(lookback, n_features)`` is
                also accepted and broadcast.

        Returns:
            ``(batch,)`` predicted-return array, or scalar for single input.
        """
        _check_torch()
        if not self._fitted:
            msg = "PatchTSTEquitiesModel has not been trained. Call train() first."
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
        """Return a dict of arch hyperparams for ``config.json`` persistence."""
        return {
            "input_dim": self.input_dim,
            "lookback": self.lookback,
            "patch_size": self.patch_size,
            "d_model": self.d_model,
            "n_heads": self.n_heads,
            "n_layers": self.n_layers,
            "d_ff": self.d_ff,
            "dropout": self.dropout,
        }

    @classmethod
    def from_checkpoint(
        cls,
        state_dict: dict[str, Any],
        config: dict[str, Any],
    ) -> PatchTSTEquitiesModel:
        """Reconstruct a fitted model from a checkpoint dict + config."""
        _check_torch()
        arch = config.get("architecture", config)
        model = cls(
            input_dim=arch["input_dim"],
            lookback=arch["lookback"],
            patch_size=arch.get("patch_size", 6),
            d_model=arch.get("d_model", 32),
            n_heads=arch.get("n_heads", 4),
            n_layers=arch.get("n_layers", 3),
            d_ff=arch.get("d_ff", 64),
            dropout=arch.get("dropout", 0.1),
        )
        model._net.load_state_dict(state_dict)
        model._fitted = True
        return model


class PatchTSTEquitiesTrainer:
    """Train a :class:`PatchTSTEquitiesModel` on a cross-sectional panel.

    Example::

        trainer = PatchTSTEquitiesTrainer()
        model = trainer.train(
            panel_df=feature_panel,
            feature_cols=feature_names,
            config=EquitiesDLExpertConfig(),
        )
        trainer.persist(model, "models/equities_v8d/patch_tst")
    """

    def train(
        self,
        panel_df: pd.DataFrame,
        feature_cols: list[str],
        *,
        config: EquitiesDLExpertConfig | None = None,
        patch_size: int = 6,
        d_model: int = 32,
        n_heads: int = 4,
        n_layers: int = 3,
        d_ff: int = 64,
        dropout: float = 0.1,
        label_col: str | None = None,
    ) -> PatchTSTEquitiesModel:
        """Train PatchTST on a cross-sectional equities panel.

        Args:
            panel_df: Panel with columns ``['as_of', 'ticker', 'close',
                <feature_cols...>]``. If ``label_col`` is None, this method
                computes the 21d forward return label from ``close`` and
                stores it inline.
            feature_cols: Feature column names (determines ``input_dim``).
            config: Cross-cutting training hyperparams (lookback, lr,
                epochs, etc.).  Defaults to :class:`EquitiesDLExpertConfig`.
            label_col: If provided, use this pre-computed label column;
                otherwise compute from forward returns.
        """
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

        with log_timing(logger, "patch_tst_eq_sequence_build"):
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

        X_train_t = torch.nan_to_num(
            torch.from_numpy(X_train.astype(np.float32)),
            nan=0.0,
        )
        y_train_t = torch.from_numpy(y_train.astype(np.float32))
        X_val_t = torch.nan_to_num(
            torch.from_numpy(X_val.astype(np.float32)),
            nan=0.0,
        )
        y_val_t = torch.from_numpy(y_val.astype(np.float32))

        model = PatchTSTEquitiesModel(
            input_dim=len(feature_cols),
            lookback=cfg.lookback,
            patch_size=patch_size,
            d_model=d_model,
            n_heads=n_heads,
            n_layers=n_layers,
            d_ff=d_ff,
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
        logger.info("PatchTSTEquities training on %s", device)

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
            expert_name="PatchTSTEquities",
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
            "PatchTSTEquities training complete: "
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
        model: PatchTSTEquitiesModel,
        path: str | Path,
        *,
        training_config: EquitiesDLExpertConfig | None = None,
    ) -> None:
        """Write ``model.pt`` + ``config.json`` to ``path``.

        ``config.json`` records both the architecture and the training
        hyperparameters used, so the checkpoint is fully self-describing.
        """
        if not model.is_fitted:
            msg = "Cannot persist an unfitted PatchTSTEquitiesModel"
            raise RuntimeError(msg)

        config: dict[str, Any] = {
            "expert": "patch_tst",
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
