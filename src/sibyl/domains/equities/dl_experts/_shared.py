"""Shared utilities for equities deep-learning expert trainers.

All five experts (TFT, PatchTST, Mamba, KAN, ChronosLite) share the same
data plumbing: per-ticker sliding windows over a cross-sectional panel,
21d forward-return labels, chronological val split, and a sibling-dir
checkpoint format that mirrors the crypto pattern at
``crypto/chronos_lite.py:272-290``.

The panel DataFrame convention used throughout this module:

    columns: ['as_of', 'ticker', <feature_cols...>, '<label_col>']
    one row per (ticker, as_of) pair, sorted by 'as_of' within each ticker

This is the standard equities feature panel produced by
``equities.extractor.EquitiesFeatureExtractor`` when batched across tickers.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.atomic_io import CheckpointIntegrityError, atomic_checkpoint_save, sha256_file
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

try:
    import torch
except ImportError:
    torch = None  # type: ignore[assignment]


@dataclass(frozen=True)
class EquitiesDLExpertConfig:
    """Common hyperparameters shared by all five DL experts.

    Per-expert architecture knobs (patch_size, d_model, etc.) live in the
    individual trainer's ``train()`` signature; this dataclass holds only
    the cross-cutting training hyperparameters.
    """

    lookback: int = 60
    horizon_days: int = 21
    n_epochs: int = 50
    patience: int = 8
    batch_size: int = 256
    lr: float = 1e-3
    val_frac: float = 0.2
    random_state: int = 42


def compute_forward_return_labels(
    panel_df: pd.DataFrame,
    horizon_days: int = 21,
    *,
    ticker_col: str = "ticker",
    as_of_col: str = "as_of",
    close_col: str = "close",
) -> pd.Series:
    """Compute per-ticker forward-return labels over ``horizon_days``.

    Equivalent to ``TargetGenerator.compute_returns`` (see
    ``equities/labeling.py:25-43``) but materialized once at the requested
    horizon and dispatched per ticker so a panel DataFrame can be labeled
    in a single call.

    Returns a Series aligned to ``panel_df.index``. Rows for which the
    forward window extends past the available data are NaN — callers
    should drop these via ``dropna()`` before feeding to a trainer.
    """
    required = {ticker_col, as_of_col, close_col}
    missing = required - set(panel_df.columns)
    if missing:
        msg = f"panel_df missing required columns: {sorted(missing)}"
        raise ValueError(msg)

    out = pd.Series(np.nan, index=panel_df.index, dtype=np.float64, name=f"fwd_ret_{horizon_days}d")
    sorted_df = panel_df.sort_values([ticker_col, as_of_col])
    for _, group in sorted_df.groupby(ticker_col, sort=False):
        closes = group[close_col]
        fwd = closes.shift(-horizon_days) / closes - 1.0
        out.loc[fwd.index] = fwd.to_numpy()
    return out


def build_cross_sectional_sequences(
    panel_df: pd.DataFrame,
    feature_cols: list[str],
    label_col: str,
    lookback: int,
    *,
    ticker_col: str = "ticker",
    as_of_col: str = "as_of",
) -> tuple[np.ndarray, np.ndarray, list[tuple[str, Any]]]:
    """Build per-ticker sliding-window sequences from a panel.

    For each ticker, builds sliding windows of length ``lookback`` over its
    own time series. The label for window ``i`` is the label at the window's
    *terminal* timestamp (consistent with crypto's pattern at
    ``crypto/patch_tst_trainer.py:258-261``).

    Returns
    -------
    X : np.ndarray of shape (n_sequences, lookback, n_features)
    y : np.ndarray of shape (n_sequences,)
    group_ids : list of (ticker, as_of) tuples, length n_sequences
        Preserves the (ticker, as_of) tuple at the terminal timestamp of
        each window so cross-sectional IC scoring can group predictions by
        date downstream.
    """
    n_features = len(feature_cols)
    if n_features == 0:
        msg = "feature_cols is empty"
        raise ValueError(msg)

    sequences: list[np.ndarray] = []
    seq_labels: list[float] = []
    group_ids: list[tuple[str, Any]] = []

    sorted_df = panel_df.sort_values([ticker_col, as_of_col])
    for ticker, group in sorted_df.groupby(ticker_col, sort=False):
        if len(group) < lookback + 1:
            continue
        labels = group[label_col].to_numpy(dtype=np.float64)
        as_ofs = group[as_of_col].to_numpy()
        feats = group[feature_cols].to_numpy(dtype=np.float32)

        # Window terminating at index i covers feats[i-lookback:i],
        # labeled with labels[i].  Skip windows where the label is NaN
        # (forward-return label couldn't be computed at the terminal date).
        for i in range(lookback, len(group)):
            label = labels[i]
            if not np.isfinite(label):
                continue
            sequences.append(feats[i - lookback : i])
            seq_labels.append(float(label))
            group_ids.append((str(ticker), as_ofs[i]))

    if not sequences:
        return (
            np.empty((0, lookback, n_features), dtype=np.float32),
            np.empty((0,), dtype=np.float32),
            [],
        )

    return (
        np.asarray(sequences, dtype=np.float32),
        np.asarray(seq_labels, dtype=np.float32),
        group_ids,
    )


def temporal_train_val_split(
    X: np.ndarray,
    y: np.ndarray,
    group_ids: list[tuple[str, Any]],
    val_frac: float = 0.2,
) -> tuple[
    tuple[np.ndarray, np.ndarray, list[tuple[str, Any]]],
    tuple[np.ndarray, np.ndarray, list[tuple[str, Any]]],
]:
    """Chronological train/val split using terminal as_of of each window.

    The validation slice is the *most recent* ``val_frac`` of distinct
    as_of dates across all tickers — preventing temporal leakage that
    a per-row split would introduce when one ticker's late-2025 windows
    leak the same calendar date that another ticker's training window sees.

    Returns ``((X_train, y_train, groups_train), (X_val, y_val, groups_val))``.
    """
    if len(X) != len(y) or len(X) != len(group_ids):
        msg = f"length mismatch: X={len(X)} y={len(y)} groups={len(group_ids)}"
        raise ValueError(msg)
    if len(X) == 0:
        empty: tuple[np.ndarray, np.ndarray, list[tuple[str, str]]] = (
            np.asarray(X),
            np.asarray(y),
            [],
        )
        return empty, empty

    distinct_dates = sorted({as_of for _, as_of in group_ids})
    if len(distinct_dates) < 2:
        # Degenerate panel — single date.  Return all as train; val empty.
        return (X, y, list(group_ids)), (
            np.empty((0, *X.shape[1:]), dtype=X.dtype),
            np.empty((0,), dtype=y.dtype),
            [],
        )

    n_val_dates = max(1, int(round(len(distinct_dates) * val_frac)))
    val_cutoff = distinct_dates[-n_val_dates]

    train_idx: list[int] = []
    val_idx: list[int] = []
    for i, (_, as_of) in enumerate(group_ids):
        if as_of >= val_cutoff:
            val_idx.append(i)
        else:
            train_idx.append(i)

    train_arr_idx = np.asarray(train_idx, dtype=np.int64)
    val_arr_idx = np.asarray(val_idx, dtype=np.int64)

    train_pack = (
        X[train_arr_idx] if len(train_arr_idx) else np.empty((0, *X.shape[1:]), dtype=X.dtype),
        y[train_arr_idx] if len(train_arr_idx) else np.empty((0,), dtype=y.dtype),
        [group_ids[i] for i in train_idx],
    )
    val_pack = (
        X[val_arr_idx] if len(val_arr_idx) else np.empty((0, *X.shape[1:]), dtype=X.dtype),
        y[val_arr_idx] if len(val_arr_idx) else np.empty((0,), dtype=y.dtype),
        [group_ids[i] for i in val_idx],
    )
    return train_pack, val_pack


def save_expert_checkpoint(
    state_dict: dict[str, Any],
    config: dict[str, Any],
    path: str | Path,
) -> None:
    """Persist a trained DL expert to a sibling directory.

    Writes ``<path>/model.pt`` (state dict) + ``<path>/config.json``
    (architecture + training hyperparams). Mirrors the crypto pattern at
    ``crypto/chronos_lite.py:272-290`` so the existing equities loader at
    ``equities/model.py:239-282`` can pick up the new dirs.

    Shared by all 5 equities DL expert trainers (kan/mamba/tft/patch_tst/
    chronos_lite) — one conversion to :func:`atomic_checkpoint_save` here
    closes the crash window for every caller.
    """
    if torch is None:
        msg = "save_expert_checkpoint requires PyTorch. pip install 'sibyl[deep]'"
        raise ImportError(msg)

    save_dir = Path(path)
    save_dir.mkdir(parents=True, exist_ok=True)
    # The pre-conversion writer used json.dumps(..., default=str) — configs
    # here can carry numpy scalars / Paths / datetimes. atomic_checkpoint_save
    # serializes without a default, so stringify-sanitize FIRST or a save
    # that used to succeed raises TypeError mid-save.
    config = json.loads(json.dumps(config, default=str))
    # Config committed FIRST (carrying the staged weights' hash), weights
    # renamed LAST: every crash state is consistent or fails loud at load.
    atomic_checkpoint_save(state_dict, save_dir / "model.pt", config, save_dir / "config.json")


def load_expert_checkpoint(path: str | Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load a checkpoint written by :func:`save_expert_checkpoint`.

    Returns ``(state_dict, config)``. State dict is loaded onto CPU; callers
    should ``.to(device)`` after constructing the network.
    """
    if torch is None:
        msg = "load_expert_checkpoint requires PyTorch. pip install 'sibyl[deep]'"
        raise ImportError(msg)

    load_dir = Path(path)
    config = json.loads((load_dir / "config.json").read_text())
    weights_path = load_dir / "model.pt"
    expected_sha256 = config.get("weights_sha256")
    if expected_sha256 is not None:
        actual_sha256 = sha256_file(weights_path)
        if actual_sha256 != expected_sha256:
            expert_name = config.get("expert", "unknown")
            raise CheckpointIntegrityError(
                f"equities dl-expert '{expert_name}' checkpoint at {load_dir}: "
                f"weights_sha256 mismatch (config expects {expected_sha256}, "
                f"weights file hashes to {actual_sha256}) — config.json and "
                "model.pt come from different save() calls (mixed-write window)"
            )
    # else: legacy artifact saved before weights_sha256 existed — load as before.

    state_dict = torch.load(
        weights_path,
        weights_only=True,
        map_location="cpu",
    )
    return state_dict, config


def asdict_config(config: EquitiesDLExpertConfig) -> dict[str, Any]:
    """Serialize an :class:`EquitiesDLExpertConfig` to a plain dict.

    Convenience wrapper so trainers can stash the shared config in
    ``config.json`` alongside their per-expert hyperparams.
    """
    return asdict(config)


def rank_ic(predictions: np.ndarray, realized: np.ndarray) -> float:
    """Spearman rank correlation between predicted and realized returns.

    Returns 0.0 if the inputs are degenerate (constant, NaN, < 2 samples).
    Used for training-time diagnostics; production rank-IC scoring runs via
    :func:`sibyl.research.tournament.score_round_for_challenger`.
    """
    pred = np.asarray(predictions, dtype=np.float64).ravel()
    real = np.asarray(realized, dtype=np.float64).ravel()
    if len(pred) < 2 or len(pred) != len(real):
        return 0.0
    finite = np.isfinite(pred) & np.isfinite(real)
    if finite.sum() < 2:
        return 0.0
    pred = pred[finite]
    real = real[finite]
    pred_ranks = pd.Series(pred).rank().to_numpy()
    real_ranks = pd.Series(real).rank().to_numpy()
    if pred_ranks.std() < 1e-12 or real_ranks.std() < 1e-12:
        return 0.0
    corr = float(np.corrcoef(pred_ranks, real_ranks)[0, 1])
    return 0.0 if not np.isfinite(corr) else corr


def run_regression_training_loop(
    net: Any,
    X_train: Any,
    y_train: Any,
    X_val: Any,
    y_val: Any,
    *,
    n_epochs: int,
    patience: int,
    batch_size: int,
    lr: float,
    expert_name: str,
) -> tuple[float, int, dict[str, Any]]:
    """Adam + MSELoss + early-stopping loop shared by all 5 DL experts.

    Mirrors the per-trainer loop in ``crypto/patch_tst_trainer.py:172-217``.
    Returns ``(best_val_mse, final_epoch, best_state_dict_cpu)``. The caller
    is responsible for moving ``net`` and tensors to the appropriate device
    before calling this function — the loop does not handle device placement.
    """
    if torch is None:
        msg = "run_regression_training_loop requires PyTorch. pip install 'sibyl[deep]'"
        raise ImportError(msg)

    import torch.nn as nn
    from torch.utils.data import DataLoader, TensorDataset

    train_ds = TensorDataset(X_train, y_train)
    train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)

    optimizer = torch.optim.Adam(net.parameters(), lr=lr)
    criterion = nn.MSELoss()

    best_val_loss = float("inf")
    patience_counter = 0
    best_state: dict[str, Any] | None = None
    final_epoch = 0

    with log_timing(logger, f"{expert_name}_train_loop"):
        for epoch in range(n_epochs):
            net.train()
            train_loss = 0.0
            n_batches = 0
            for xb, yb in train_loader:
                optimizer.zero_grad()
                pred = net(xb).squeeze(-1)
                loss = criterion(pred, yb)
                loss.backward()
                optimizer.step()
                train_loss += float(loss.item())
                n_batches += 1
            avg_train_loss = train_loss / max(n_batches, 1)

            net.eval()
            with torch.no_grad():
                val_pred = net(X_val).squeeze(-1)
                val_loss = float(criterion(val_pred, y_val).item())

            if val_loss < best_val_loss:
                best_val_loss = val_loss
                patience_counter = 0
                best_state = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
            else:
                patience_counter += 1

            final_epoch = epoch + 1

            if (epoch + 1) % 10 == 0:
                logger.info(
                    "%s epoch %d/%d: train_mse=%.6f val_mse=%.6f",
                    expert_name,
                    epoch + 1,
                    n_epochs,
                    avg_train_loss,
                    val_loss,
                )

            if patience_counter >= patience:
                logger.info("%s early stopping at epoch %d", expert_name, epoch + 1)
                break

    return best_val_loss, final_epoch, (best_state if best_state is not None else {})
