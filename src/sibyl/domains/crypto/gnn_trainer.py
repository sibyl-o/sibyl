"""Trainer for GNN cross-asset dependency model.

Loads multi-asset OHLCV data, computes rolling correlations for adjacency
initialisation, and trains the graph neural network.

Follows the same pattern as :class:`WaveNetTrainer` -- reuses temporal
split with early stopping and returns a fitted model.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from sibyl.log_config import log_timing

if TYPE_CHECKING:
    from sibyl.domains.crypto.gnn_model import GNNCryptoModel

logger = logging.getLogger(__name__)

try:
    import torch
except ImportError:
    torch = None  # type: ignore[assignment]


class GNNTrainer:
    """Train a :class:`GNNCryptoModel` on multi-asset sequential crypto data.

    Unlike the single-asset trainers (WaveNet, TFT, etc.) this trainer
    expects *multiple* DataFrames -- one per asset -- so it can build
    the multi-node graph input ``(N, n_assets, lookback, features)``.

    Example::

        trainer = GNNTrainer()
        dfs = {"BTC": btc_df, "ETH": eth_df, "SOL": sol_df}
        model = trainer.train(
            dfs=dfs,
            feature_cols=["close", "volume", "rsi", "macd", "bb_width"],
            label_col="label",
            target_asset="BTC",
        )
        model.save("models/crypto_v15/gnn")
    """

    # ------------------------------------------------------------------
    # Static helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _build_multi_asset_sequences(
        dfs: dict[str, pd.DataFrame],
        feature_cols: list[str],
        label_col: str,
        lookback: int,
        target_asset: str,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Build ``(X, y)`` from multiple asset DataFrames.

        Each DataFrame must be time-sorted and share a common time index
        (i.e. same length after alignment).  Missing features are filled
        with zero.

        Parameters
        ----------
        dfs : dict[str, DataFrame]
            ``{asset_name: df}`` where ``df`` has columns
            ``feature_cols + [label_col]`` and is sorted by time.
        feature_cols : list[str]
            Feature columns shared across assets.
        label_col : str
            Column with binary labels (only used for ``target_asset``).
        lookback : int
            Sequence length per window.
        target_asset : str
            Asset whose labels define ``y``.

        Returns
        -------
        tuple[np.ndarray, np.ndarray]
            ``X`` of shape ``(N_sequences, n_assets, lookback, n_features)``
            and ``y`` of shape ``(N_sequences,)``.
        """
        asset_names = list(dfs.keys())
        n_assets = len(asset_names)
        n_features = len(feature_cols)

        # Ensure target asset is first (node 0).
        if target_asset in asset_names:
            asset_names.remove(target_asset)
            asset_names.insert(0, target_asset)

        # Build feature matrices per asset, aligned to shortest length.
        min_len = min(len(df) for df in dfs.values())
        if min_len < lookback + 1:
            return (
                np.empty((0, n_assets, lookback, n_features), dtype=np.float32),
                np.empty((0,), dtype=np.float32),
            )

        # Extract feature arrays (tail-aligned to min_len).
        arrays: list[np.ndarray] = []
        for name in asset_names:
            df = dfs[name].tail(min_len).reset_index(drop=True)
            cols_present = [c for c in feature_cols if c in df.columns]
            feat = np.zeros((min_len, n_features), dtype=np.float32)
            if cols_present:
                feat[:, : len(cols_present)] = df[cols_present].values.astype(np.float32)
            arrays.append(feat)

        # Target labels
        target_df = dfs[target_asset].tail(min_len).reset_index(drop=True)
        labels = target_df[label_col].values.astype(np.float32)

        # Build sliding windows
        stacked = np.stack(arrays, axis=0)  # (n_assets, min_len, n_features)

        sequences: list[np.ndarray] = []
        seq_labels: list[float] = []
        for i in range(lookback, min_len):
            seq = stacked[:, i - lookback : i, :]  # (n_assets, lookback, F)
            sequences.append(seq)
            seq_labels.append(float(labels[i]))

        X = np.array(sequences, dtype=np.float32)  # (N, n_assets, L, F)
        y = np.array(seq_labels, dtype=np.float32)  # (N,)
        return X, y

    @staticmethod
    def _compute_correlation_matrix(
        dfs: dict[str, pd.DataFrame],
        window: int = 30,
        price_col: str = "close",
    ) -> np.ndarray:
        """Compute average rolling Pearson correlation between asset returns.

        Parameters
        ----------
        dfs : dict[str, DataFrame]
            ``{asset_name: df}`` each containing at least ``price_col``.
        window : int
            Rolling window for correlation computation.
        price_col : str
            Column name for closing price (used to compute log returns).

        Returns
        -------
        np.ndarray
            ``(n_assets, n_assets)`` correlation matrix with values in
            ``[0, 1]`` (absolute correlations, since the graph is
            undirected and we care about dependency strength).
        """
        asset_names = list(dfs.keys())
        n = len(asset_names)

        # Collect log returns, aligned to shortest
        min_len = min(len(df) for df in dfs.values())
        returns_dict: dict[str, np.ndarray] = {}
        for name in asset_names:
            df = dfs[name].tail(min_len).reset_index(drop=True)
            if price_col in df.columns:
                prices = df[price_col].values.astype(np.float64)
                prices = np.where(prices <= 0, 1e-8, prices)
                log_ret = np.diff(np.log(prices))
                returns_dict[name] = log_ret
            else:
                returns_dict[name] = np.zeros(min_len - 1)

        # Build returns DataFrame for rolling correlation
        ret_df = pd.DataFrame(returns_dict)

        if len(ret_df) < window:
            # Not enough data for rolling correlation -- return identity
            return np.eye(n, dtype=np.float32)

        # Average rolling correlation (absolute values for dependency strength)
        rolling_corr = ret_df.rolling(window=window).corr()
        # Mean across time windows, yielding (n, n)
        mean_corr = rolling_corr.groupby(level=1).mean()

        # Reorder to match asset_names ordering
        corr_matrix = np.eye(n, dtype=np.float32)
        for i, a in enumerate(asset_names):
            for j, b in enumerate(asset_names):
                if a in mean_corr.index and b in mean_corr.columns:
                    val = mean_corr.loc[a, b]
                    corr_matrix[i, j] = float(abs(val)) if not np.isnan(val) else 0.0

        return corr_matrix

    # ------------------------------------------------------------------
    # Main training method
    # ------------------------------------------------------------------

    def train(
        self,
        dfs: dict[str, pd.DataFrame],
        feature_cols: list[str],
        label_col: str = "label",
        lookback: int = 30,
        target_asset: str = "BTC",
        n_epochs: int = 50,
        batch_size: int = 32,
        lr: float = 1e-3,
        val_frac: float = 0.2,
        hidden_dim: int = 32,
        n_gnn_layers: int = 2,
        n_temporal_layers: int = 1,
        dropout: float = 0.1,
        learn_adjacency: bool = True,
        node_embed_dim: int = 16,
        correlation_window: int = 30,
        patience: int = 5,
        verbose: bool = True,
    ) -> GNNCryptoModel:
        """Train GNN on multi-asset data.

        Parameters
        ----------
        dfs : dict[str, DataFrame]
            ``{asset_name: df}`` time-sorted DataFrames.
        feature_cols : list[str]
            Feature columns shared across all assets.
        label_col : str
            Binary label column (in ``target_asset`` df).
        lookback : int
            Number of time bars per sequence.
        target_asset : str
            Which asset to predict.
        n_epochs : int
            Maximum training epochs.
        batch_size : int
            Mini-batch size.
        lr : float
            Learning rate.
        val_frac : float
            Fraction for temporal validation split.
        hidden_dim : int
            GRU / GCN hidden dimension.
        n_gnn_layers : int
            Number of GCN layers.
        n_temporal_layers : int
            Number of GRU layers per node.
        dropout : float
            Dropout probability.
        learn_adjacency : bool
            Whether to learn adjacency end-to-end.
        node_embed_dim : int
            Node embedding dim for learned adjacency.
        correlation_window : int
            Window for rolling correlation adjacency init.
        patience : int
            Early-stopping patience.
        verbose : bool
            Log training progress.

        Returns
        -------
        GNNCryptoModel
            Trained model with ``is_fitted == True``.
        """
        from sibyl.domains.crypto.gnn_model import GNNConfig, GNNCryptoModel

        if torch is None:
            raise ImportError("GNNTrainer requires torch. pip install 'sibyl[deep]'")

        asset_names = list(dfs.keys())
        # Ensure target_asset is first
        if target_asset in asset_names:
            asset_names.remove(target_asset)
            asset_names.insert(0, target_asset)

        logger.info(
            "GNN trainer: %d assets, %d features, lookback=%d, target=%s",
            len(asset_names),
            len(feature_cols),
            lookback,
            target_asset,
        )

        # Sort each df by time
        sorted_dfs: dict[str, pd.DataFrame] = {}
        for name in asset_names:
            df = dfs[name]
            if "as_of" in df.columns:
                df = df.sort_values("as_of").reset_index(drop=True)
            sorted_dfs[name] = df

        # Build sequences
        with log_timing(logger, "gnn_sequence_build"):
            X, y = self._build_multi_asset_sequences(
                sorted_dfs,
                feature_cols,
                label_col,
                lookback,
                target_asset,
            )

        if len(X) < 10:
            raise ValueError(
                f"Only {len(X)} sequences built (need >= 10). "
                f"Each asset needs at least {lookback + 10} time-aligned rows."
            )

        logger.info("Built %d multi-asset sequences, shape %s", len(X), X.shape)

        # Compute correlation matrix for adjacency initialisation
        with log_timing(logger, "gnn_correlation_matrix"):
            corr_matrix = self._compute_correlation_matrix(
                sorted_dfs,
                window=correlation_window,
            )

        # Configure model
        config = GNNConfig(
            lookback=lookback,
            n_assets=len(asset_names),
            hidden_dim=hidden_dim,
            n_gnn_layers=n_gnn_layers,
            n_temporal_layers=n_temporal_layers,
            dropout=dropout,
            correlation_window=correlation_window,
            learn_adjacency=learn_adjacency,
            node_embed_dim=node_embed_dim,
            n_epochs=n_epochs,
            batch_size=batch_size,
            lr=lr,
            target_asset=target_asset,
            asset_names=asset_names,
        )

        model = GNNCryptoModel(input_dim=len(feature_cols), config=config)

        # Train
        with log_timing(logger, "gnn_train"):
            val_losses = model.fit(
                X,
                y,
                correlation_matrix=corr_matrix,
                val_frac=val_frac,
                patience=patience,
                verbose=verbose,
            )

        logger.info(
            "GNN training done: %d val losses, best=%.4f",
            len(val_losses),
            min(val_losses) if val_losses else float("inf"),
        )
        return model
