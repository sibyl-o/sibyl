"""Self-supervised MAE pretraining for equity feature sequences.

Companion to ``sibyl.domains.crypto.pretrainer.MaskedAutoencoderPretrainer``
but adapted for equity data shape: cross-sectional (ticker × date)
feature rows rather than crypto's (asset × bar) time series. The
unsupervised pretraining target is the same — reconstruct randomly
masked patches of historical feature sequences via the
``MaskedAutoencoderNetwork`` (which matches PatchTST's encoder).

The encoder weights persist to
``models/<output_dir>/equities_pretrained_encoder.pt`` and can be
transferred to any equities DL expert that uses the same patch layout
(EquitiesTFTModel, the existing ConditionalAutoencoder is a separate
*supervised* path, so it doesn't consume these weights).

Stage 3g design choices:

* **Per-ticker sequences.** For each ticker in the universe we order
  its rows by date and build sliding windows of ``lookback`` rows.
  Each window becomes one training sample of shape ``(lookback,
  n_features)``. Tickers with fewer than ``lookback + 1`` rows are
  skipped (insufficient history for a single window).
* **Channel-independent masking.** The MAE network masks patches
  independently per feature channel (matches PatchTST's design), so
  the pretrained encoder generalizes across the full equity feature
  set without baking in feature-specific assumptions.
* **NaN handling.** Equity features have meaningful NaN structure
  (e.g. options metrics absent for non-listed stocks). For pretraining
  we fill NaNs with zero before sequence assembly — the masking
  objective is reconstruction quality, not predictive accuracy, so
  NaN→0 doesn't bias the encoder toward a specific feature semantic.
* **Light training schedule.** Daily timer fires Mon-Sat → fast
  convergence on a fresh window matters more than absolute loss.
  Default 5 epochs, batch size 64, lr 1e-3. Operators can tune via
  ``EquityPretrainConfig``.

Usage::

    from sibyl.domains.equities.pretrainer import EquityMAEPretrainer

    pretrainer = EquityMAEPretrainer(lookback=30)
    encoder_path = pretrainer.pretrain(
        df=feature_df,            # MultiIndex (ticker, date), feature cols
        feature_cols=feat_names,  # list of column names to use
        output_dir=Path("models/equities_pretrain_20260430"),
    )
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.atomic_io import atomic_torch_save, atomic_write_text

logger = logging.getLogger(__name__)

try:
    import torch
    from torch.utils.data import DataLoader, TensorDataset
except ImportError:
    # mypy: newer versions report ``Cannot assign to a type [misc]`` for
    # the class-rebinding pattern even with ``[assignment]`` ignored.
    # Pin both codes so the optional-import shim builds against any
    # mypy version we might pin to.
    torch = None  # type: ignore[assignment,misc]
    DataLoader = None  # type: ignore[assignment,misc]
    TensorDataset = None  # type: ignore[assignment,misc]


@dataclass
class EquityPretrainConfig:
    """Hyperparameters for the equity MAE pretrainer.

    Defaults are tuned for daily timer execution (~5–15 min on GPU,
    30–60 min on CPU). Operators tuning for quality should bump
    ``n_epochs`` and ``batch_size``.
    """

    lookback: int = 30
    patch_size: int = 6
    d_model: int = 32
    n_heads: int = 4
    n_layers: int = 3
    d_ff: int = 64
    dropout: float = 0.1
    mask_ratio: float = 0.4
    n_epochs: int = 5
    batch_size: int = 64
    learning_rate: float = 1e-3
    min_history_rows: int = 31  # lookback + 1
    max_tickers: int | None = None  # None = use all; cap useful for smoke tests


class EquityMAEPretrainer:
    """Train a transformer MAE on equity feature sequences.

    Wraps :class:`sibyl.learning.masked_autoencoder.MaskedAutoencoderNetwork`
    and handles the equity-specific data assembly + training loop.
    Imports torch lazily so test environments without torch installed
    skip cleanly via ``ImportError``.
    """

    def __init__(self, config: EquityPretrainConfig | None = None) -> None:
        self.config = config or EquityPretrainConfig()

    # ── Data assembly ─────────────────────────────────────────────────

    def _build_sequences(
        self,
        df: pd.DataFrame,
        feature_cols: list[str],
    ) -> np.ndarray:
        """Reshape (ticker, date) feature rows into (N, L, F) sequences.

        Skips tickers with insufficient history. Fills NaNs with 0.0
        per the docstring's design note. Returns a contiguous float32
        ndarray suitable for a single torch tensor.
        """
        if df.empty:
            return np.empty((0, self.config.lookback, len(feature_cols)), dtype=np.float32)
        if not isinstance(df.index, pd.MultiIndex) or "ticker" not in df.index.names:
            raise ValueError(
                f"EquityMAEPretrainer expects MultiIndex (ticker, date); got names={df.index.names}"
            )
        # Restrict to declared feature_cols (drop any extras the caller
        # didn't ask the encoder to learn) + fill NaN.
        keep = [c for c in feature_cols if c in df.columns]
        if not keep:
            raise ValueError(
                "EquityMAEPretrainer: none of the requested feature_cols are present in df.columns"
            )
        if len(keep) < len(feature_cols):
            missing = [c for c in feature_cols if c not in df.columns]
            logger.warning(
                "EquityMAEPretrainer: %d feature(s) not in df, dropping: %s",
                len(missing),
                missing[:5],
            )
        slim = df[keep].fillna(0.0).astype(np.float32)

        windows: list[np.ndarray] = []
        lookback = self.config.lookback
        min_rows = self.config.min_history_rows

        ticker_groups = slim.groupby(level="ticker", sort=False, observed=True)
        n_tickers = 0
        for ticker, ticker_df in ticker_groups:
            if self.config.max_tickers is not None and n_tickers >= self.config.max_tickers:
                break
            if len(ticker_df) < min_rows:
                continue
            sorted_df = ticker_df.sort_index(level="date")
            arr = sorted_df.to_numpy(dtype=np.float32)
            # Sliding-window: rows i..i+lookback for i in [0, len-lookback]
            for i in range(len(arr) - lookback + 1):
                windows.append(arr[i : i + lookback])
            n_tickers += 1

        if not windows:
            return np.empty((0, lookback, len(keep)), dtype=np.float32)
        return np.stack(windows, axis=0)

    # ── Training loop ─────────────────────────────────────────────────

    def pretrain(
        self,
        *,
        df: pd.DataFrame,
        feature_cols: list[str],
        output_dir: Path | str,
    ) -> Path:
        """Train the MAE on equity feature sequences. Returns encoder
        weights path.

        Raises ``ImportError`` if torch is not installed; the caller
        should catch and skip (matches the crypto pretrainer's
        contract). Raises ``ValueError`` for malformed inputs that the
        timer should surface as a real failure (no silent no-op).
        """
        if torch is None:
            raise ImportError(
                "EquityMAEPretrainer requires PyTorch. "
                "Install via: pip install 'sibyl[crypto]' or pip install torch"
            )

        from sibyl.learning.device import get_device
        from sibyl.learning.masked_autoencoder import MaskedAutoencoderNetwork

        cfg = self.config
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        # Assemble training tensor
        sequences = self._build_sequences(df, feature_cols)
        if sequences.size == 0:
            raise ValueError(
                f"EquityMAEPretrainer: no training sequences after assembly "
                f"(min_history_rows={cfg.min_history_rows}, lookback={cfg.lookback}). "
                f"Either increase the data window or lower min_history_rows."
            )
        n_samples, lookback, n_features = sequences.shape
        logger.info(
            "EquityMAEPretrainer: assembled %d sequences (lookback=%d, n_features=%d)",
            n_samples,
            lookback,
            n_features,
        )

        device = get_device()
        x_tensor = torch.from_numpy(sequences).to(device)
        ds = TensorDataset(x_tensor)
        loader = DataLoader(
            ds,
            batch_size=cfg.batch_size,
            shuffle=True,
            drop_last=False,
        )

        # Build network
        net = MaskedAutoencoderNetwork(
            n_features=n_features,
            lookback=cfg.lookback,
            patch_size=cfg.patch_size,
            d_model=cfg.d_model,
            n_heads=cfg.n_heads,
            n_layers=cfg.n_layers,
            d_ff=cfg.d_ff,
            dropout=cfg.dropout,
        ).to(device)

        optim = torch.optim.AdamW(net.parameters(), lr=cfg.learning_rate)

        # Training loop. Channel-independent reshape happens inside
        # forward_pretrain; we just feed (B, L, F) batches.
        net.train()
        for epoch in range(cfg.n_epochs):
            epoch_loss = 0.0
            n_batches = 0
            for (xb,) in loader:
                optim.zero_grad()
                loss = net.forward_pretrain(xb, mask_ratio=cfg.mask_ratio)
                loss.backward()
                optim.step()
                epoch_loss += float(loss.item())
                n_batches += 1
            mean_loss = epoch_loss / max(n_batches, 1)
            logger.info(
                "EquityMAEPretrainer: epoch %d/%d  mean_loss=%.6f",
                epoch + 1,
                cfg.n_epochs,
                mean_loss,
            )

        # Save encoder weights only (transfer-friendly). The reconstruction
        # config lives INSIDE this one torch payload (n_features/lookback/...),
        # so there's no separate config file to tear against it — atomic write
        # only, no hash-verify machinery needed.
        encoder_state = net.get_encoder_state_dict()
        encoder_path = out_dir / "equities_pretrained_encoder.pt"
        atomic_torch_save(
            {
                "state_dict": encoder_state,
                "n_features": n_features,
                "lookback": cfg.lookback,
                "patch_size": cfg.patch_size,
                "d_model": cfg.d_model,
                "n_heads": cfg.n_heads,
                "n_layers": cfg.n_layers,
                "d_ff": cfg.d_ff,
            },
            encoder_path,
        )
        logger.info("EquityMAEPretrainer: encoder saved to %s", encoder_path)

        # Companion metadata for downstream consumers — informational only,
        # not required to reconstruct the encoder above (that config is
        # embedded in the .pt payload itself), so this is an independent
        # atomic write with no cross-file hash-verify pairing.
        metadata = {
            "n_samples": int(n_samples),
            "n_features": int(n_features),
            "lookback": int(lookback),
            "n_epochs": int(cfg.n_epochs),
            "feature_cols": list(feature_cols),
        }
        meta_path = out_dir / "equities_pretrained_encoder.meta.json"
        import json

        atomic_write_text(meta_path, json.dumps(metadata, indent=2))

        return encoder_path


def pretrain_equities(
    *,
    output_dir: str | Path,
    window_days: int = 30,
    config: EquityPretrainConfig | None = None,
    data_dir: str = "data/equities",
    universe_file: str | None = None,
) -> dict[str, Any]:
    """Standalone entry point for the equities trainer's --pretrain-only
    path.

    Loads the equity feature matrix via ``EquitiesModelTrainer``'s
    existing ``_build_feature_matrix`` (so feature engineering stays
    in one place — we don't fork the equities feature pipeline),
    restricts to the last ``window_days`` of data, and runs the MAE
    pretrainer. Returns a JSON-serializable summary dict.

    Caller (cli/training.py:_train_equities) wraps this in the same
    early-return shape as the crypto trainer's pretrain_only branch.
    """
    from sibyl.domains.equities.trainer import (
        EquitiesModelTrainer,
        EquitiesTrainerConfig,
    )

    cfg = EquitiesTrainerConfig(
        data_dir=data_dir,
        output_dir=str(output_dir),
        universe_file=universe_file,
    )
    trainer = EquitiesModelTrainer(config=cfg)

    # Build the feature matrix using the trainer's existing private path.
    # We treat this as a focused use of the existing pipeline rather
    # than replicating it — same point-in-time + universe semantics.
    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse

    store = EquityDataStore(cfg.data_dir)
    universe = EquityUniverse()
    feature_df, _target_series = trainer._build_feature_matrix(
        store,
        universe,
        progress_cb=None,
        tickers=None,
    )

    # Restrict to the last `window_days` of data for daily-timer
    # bounded compute. The 'date' index is the second level of the
    # MultiIndex (ticker, date).
    if not feature_df.empty and isinstance(feature_df.index, pd.MultiIndex):
        date_idx = feature_df.index.get_level_values("date")
        cutoff = date_idx.max() - pd.Timedelta(days=window_days)
        feature_df = feature_df[date_idx >= cutoff]

    feature_cols = [c for c in feature_df.columns if feature_df[c].dtype.kind in "fiub"]

    pretrainer = EquityMAEPretrainer(config=config)
    encoder_path = pretrainer.pretrain(
        df=feature_df,
        feature_cols=feature_cols,
        output_dir=output_dir,
    )

    return {
        "pretrain_only": True,
        "domain": "equities",
        "encoder_path": str(encoder_path),
        "n_samples": int(len(feature_df)),
        "n_features": len(feature_cols),
        "window_days": window_days,
        "output_dir": str(output_dir),
    }
