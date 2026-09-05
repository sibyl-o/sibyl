"""GNN cross-asset dependency modeling for crypto prediction.

Graph neural network over crypto asset graph (BTC, ETH, SOL, etc.).
Models cross-asset dependencies via message passing with a learned
adjacency matrix, capturing contagion and correlation patterns.

Based on: Wu et al. 2020 "MTGNN", Cao et al. 2021 "StemGNN".

CPU-only by design -- graph is small (10-50 nodes), training ~10min,
inference <100ms. Uses pure PyTorch GCN when torch-geometric unavailable.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import (
    CheckpointIntegrityError,
    atomic_checkpoint_save,
    atomic_write_bytes,
    sha256_file,
)
from sibyl.learning.sequence_expert import SequenceExpert

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
    import torch.nn.functional as F
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]

try:
    from sibyl.learning.device import get_device
except ImportError:

    def get_device(memory_required_mb: int = 0) -> Any:  # type: ignore[misc]
        """Fallback when learning.device unavailable."""
        if torch is not None and torch.cuda.is_available():
            return torch.device("cuda")
        return torch.device("cpu") if torch is not None else "cpu"


_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    """Raise ImportError if PyTorch is not available."""
    if torch is None:
        raise ImportError(
            "GNNCryptoModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_DEFAULT_ASSETS = [
    "BTC",
    "ETH",
    "SOL",
    "BNB",
    "XRP",
    "ADA",
    "DOGE",
    "AVAX",
    "DOT",
    "LINK",
]


@dataclass
class GNNConfig:
    """Configuration for the GNN cross-asset dependency model.

    Parameters
    ----------
    lookback : int
        Number of time bars per node sequence.
    n_assets : int
        Number of graph nodes (assets).
    hidden_dim : int
        Hidden dimension for GRU and GCN layers.
    n_gnn_layers : int
        Number of GCN message-passing layers.
    n_temporal_layers : int
        Number of GRU layers per node.
    dropout : float
        Dropout probability.
    correlation_window : int
        Rolling window for return-correlation adjacency initialisation.
    learn_adjacency : bool
        Whether to learn the adjacency end-to-end via node embeddings.
    node_embed_dim : int
        Dimensionality of learnable node embeddings for adjacency
        computation: ``A = softmax(E @ E^T)``.
    n_epochs : int
        Maximum training epochs.
    batch_size : int
        Mini-batch size.
    lr : float
        Learning rate (Adam).
    target_asset : str
        Which node's outcome to predict.
    asset_names : list[str] | None
        Ordered asset labels; auto-filled from ``_DEFAULT_ASSETS`` if *None*.
    """

    lookback: int = 30
    n_assets: int = 10
    hidden_dim: int = 32
    n_gnn_layers: int = 2
    n_temporal_layers: int = 1
    dropout: float = 0.1
    correlation_window: int = 30
    learn_adjacency: bool = True
    node_embed_dim: int = 16
    n_epochs: int = 50
    batch_size: int = 32
    lr: float = 1e-3
    target_asset: str = "BTC"
    asset_names: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.asset_names:
            self.asset_names = list(_DEFAULT_ASSETS[: self.n_assets])
        # Keep n_assets in sync.
        self.n_assets = len(self.asset_names)


# ---------------------------------------------------------------------------
# Pure-PyTorch GCN layer (no torch-geometric dependency)
# ---------------------------------------------------------------------------


class _PureGCNLayer(_BaseModule):  # type: ignore[valid-type, misc]
    r"""Pure PyTorch GCN layer.

    Implements the message-passing step:

    .. math::

        H' = \sigma\!\bigl(\tilde{D}^{-1/2}\,\tilde{A}\,
             \tilde{D}^{-1/2}\,H\,W + b\bigr)

    where :math:`\tilde{A} = A + I` (self-loops added externally).

    Parameters
    ----------
    in_dim : int
        Input feature dimension.
    out_dim : int
        Output feature dimension.
    """

    def __init__(self, in_dim: int, out_dim: int) -> None:
        super().__init__()
        self.weight = nn.Parameter(torch.randn(in_dim, out_dim) * 0.01)
        self.bias = nn.Parameter(torch.zeros(out_dim))

    def forward(self, x: torch.Tensor, adj: torch.Tensor) -> torch.Tensor:
        """Apply GCN message passing.

        Parameters
        ----------
        x : torch.Tensor
            Node features ``(B, N, D_in)``.
        adj : torch.Tensor
            Adjacency matrix ``(N, N)`` or ``(B, N, N)``.

        Returns
        -------
        torch.Tensor
            Updated node features ``(B, N, D_out)``.
        """
        # Symmetric normalisation: D^{-1/2} A D^{-1/2}
        if adj.dim() == 2:
            adj = adj.unsqueeze(0).expand(x.size(0), -1, -1)

        deg = adj.sum(dim=-1, keepdim=True).clamp(min=1e-6)
        deg_inv_sqrt = deg.pow(-0.5)
        adj_norm = adj * deg_inv_sqrt * deg_inv_sqrt.transpose(-1, -2)

        # Message passing: aggregate then transform
        h = torch.matmul(adj_norm, x)  # (B, N, D_in)
        h = torch.matmul(h, self.weight) + self.bias  # (B, N, D_out)
        return F.relu(h)


# ---------------------------------------------------------------------------
# Per-node temporal encoder
# ---------------------------------------------------------------------------


class _TemporalEncoder(_BaseModule):  # type: ignore[valid-type, misc]
    """Per-node temporal encoding via GRU.

    Processes each node's time series independently, producing a fixed-size
    hidden representation per node.

    Parameters
    ----------
    input_dim : int
        Feature dimension per time step.
    hidden_dim : int
        GRU hidden dimension (= output dim).
    n_layers : int
        Number of stacked GRU layers.
    """

    def __init__(self, input_dim: int, hidden_dim: int, n_layers: int = 1) -> None:
        super().__init__()
        self.gru = nn.GRU(
            input_dim,
            hidden_dim,
            num_layers=n_layers,
            batch_first=True,
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Encode per-node temporal sequences.

        Parameters
        ----------
        x : torch.Tensor
            ``(B, N, L, F)`` -- batch of multi-asset sequences.

        Returns
        -------
        torch.Tensor
            ``(B, N, H)`` -- one hidden vector per node per sample.
        """
        B, N, L, F_dim = x.shape
        x_flat = x.reshape(B * N, L, F_dim)
        _, h = self.gru(x_flat)  # h: (n_layers, B*N, H)
        h = h[-1].reshape(B, N, -1)  # (B, N, H)
        return h  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# Full GNN network
# ---------------------------------------------------------------------------


class _GNNNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Complete graph neural network for cross-asset binary prediction.

    Pipeline:
      1. Per-node temporal encoding: ``(B, N, L, F) -> (B, N, H)``
      2. Compute adjacency: correlation init + optional learned component
      3. GCN message-passing layers
      4. Target node readout -> MLP -> Sigmoid

    Parameters
    ----------
    input_dim : int
        Feature dimension per time step per asset.
    config : GNNConfig
        Model configuration.
    """

    def __init__(self, input_dim: int, config: GNNConfig) -> None:
        super().__init__()
        self.config = config

        self.temporal = _TemporalEncoder(
            input_dim,
            config.hidden_dim,
            n_layers=config.n_temporal_layers,
        )

        self.gcn_layers = nn.ModuleList(
            [
                _PureGCNLayer(config.hidden_dim, config.hidden_dim)
                for _ in range(config.n_gnn_layers)
            ]
        )

        self.output_head = nn.Sequential(
            nn.Linear(config.hidden_dim, config.hidden_dim // 2),
            nn.ReLU(),
            nn.Dropout(config.dropout),
            nn.Linear(config.hidden_dim // 2, 1),
            nn.Sigmoid(),
        )

        # Learnable node embeddings for adjacency: A = softmax(E @ E^T)
        if config.learn_adjacency:
            self.node_embeddings = nn.Parameter(
                torch.randn(config.n_assets, config.node_embed_dim) * 0.1
            )
        else:
            self.node_embeddings = None  # type: ignore[assignment]

        # Optional correlation-based adjacency initialisation (set externally).
        self._adj_init: torch.Tensor | None = None

    def set_adj_init(self, adj: np.ndarray) -> None:
        """Set the correlation-based adjacency initialisation matrix.

        Parameters
        ----------
        adj : np.ndarray
            ``(n_assets, n_assets)`` correlation matrix (values in [0, 1]).
        """
        self._adj_init = torch.from_numpy(adj.astype(np.float32))

    # ------------------------------------------------------------------
    # Adjacency computation
    # ------------------------------------------------------------------

    def _compute_adjacency(self, B: int) -> torch.Tensor:
        """Compute the (optionally learned) adjacency matrix.

        Returns
        -------
        torch.Tensor
            ``(B, N, N)`` adjacency.
        """
        N = self.config.n_assets

        if self.node_embeddings is not None:
            # A_learned = softmax(E @ E^T, dim=-1)  -- row-stochastic
            scores = self.node_embeddings @ self.node_embeddings.T
            A_learned = F.softmax(scores, dim=-1)
        else:
            A_learned = torch.eye(N)

        if self._adj_init is not None:
            adj_init = self._adj_init.to(A_learned.device)
            A = 0.5 * A_learned + 0.5 * adj_init
        else:
            A = A_learned

        return A.unsqueeze(0).expand(B, -1, -1)  # (B, N, N)

    # ------------------------------------------------------------------
    # Forward
    # ------------------------------------------------------------------

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass.

        Parameters
        ----------
        x : torch.Tensor
            ``(B, N, L, F)`` multi-asset feature sequences.

        Returns
        -------
        torch.Tensor
            ``(B, 1)`` probability for the target asset (node index 0).
        """
        B = x.shape[0]

        # 1. Temporal encoding per node
        h = self.temporal(x)  # (B, N, H)

        # 2. Adjacency
        adj = self._compute_adjacency(B)

        # 3. GCN message passing
        for gcn in self.gcn_layers:
            h = gcn(h, adj)

        # 4. Readout: target asset is always node index 0
        target_h = h[:, 0, :]  # (B, H)
        return self.output_head(target_h)  # type: ignore[no-any-return]  # (B, 1)


# ---------------------------------------------------------------------------
# Public model wrapper
# ---------------------------------------------------------------------------


class GNNCryptoModel(SequenceExpert):
    """GNN cross-asset dependency model for crypto probability prediction.

    Models cross-asset relationships as a graph with learned adjacency.
    Each node represents an asset, and message passing propagates information
    across the graph to predict the target asset's outcome.

    Designed to integrate as a DirichletStacker expert via
    :meth:`predict_proba` / :meth:`predict_single`.

    Parameters
    ----------
    input_dim : int
        Feature dimension per time step per asset.
    config : GNNConfig | None
        Model configuration.  Defaults to :class:`GNNConfig` defaults.

    Examples
    --------
    >>> model = GNNCryptoModel(input_dim=5, config=GNNConfig(n_assets=3))
    >>> model.fit(X_train, y_train)            # doctest: +SKIP
    >>> p = model.predict_single(X_single)     # doctest: +SKIP
    """

    def __init__(
        self,
        input_dim: int,
        config: GNNConfig | None = None,
    ) -> None:
        _check_torch()
        self.config = config or GNNConfig()
        self.input_dim = input_dim

        self._net = _GNNNetwork(input_dim, self.config)
        self._device = get_device()
        self._fitted = False

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def is_fitted(self) -> bool:
        """Whether the model has been trained."""
        return self._fitted

    @property
    def lookback(self) -> int:
        """Lookback window length."""
        return self.config.lookback

    # ------------------------------------------------------------------
    # Training
    # ------------------------------------------------------------------

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        correlation_matrix: np.ndarray | None = None,
        val_frac: float = 0.2,
        patience: int = 5,
        verbose: bool = True,
    ) -> list[float]:
        """Train on multi-asset sequences.

        Parameters
        ----------
        X : np.ndarray
            Training data ``(N, n_assets, lookback, features_per_asset)``.
        y : np.ndarray
            Binary labels for target asset ``(N,)``.
        correlation_matrix : np.ndarray | None
            ``(n_assets, n_assets)`` Pearson correlation for adjacency init.
        val_frac : float
            Fraction of samples for validation (temporal tail split).
        patience : int
            Early-stopping patience (epochs without improvement).
        verbose : bool
            Whether to log training progress.

        Returns
        -------
        list[float]
            Per-epoch validation losses.
        """
        _check_torch()
        from torch.utils.data import DataLoader, TensorDataset

        # Seed for reproducibility
        torch.manual_seed(42)

        # Set correlation adjacency
        if correlation_matrix is not None:
            self._net.set_adj_init(correlation_matrix)

        # Temporal train/val split
        n_val = max(1, int(len(X) * val_frac))
        n_train = len(X) - n_val

        X_train_t = torch.nan_to_num(
            torch.from_numpy(X[:n_train].astype(np.float32)),
            nan=0.0,
        )
        y_train_t = torch.from_numpy(y[:n_train].astype(np.float32))
        X_val_t = torch.nan_to_num(
            torch.from_numpy(X[n_train:].astype(np.float32)),
            nan=0.0,
        )
        y_val_t = torch.from_numpy(y[n_train:].astype(np.float32))

        # Device placement
        device = self._device
        if hasattr(device, "type") and device.type in ("cuda", "mps"):
            try:
                self._net.to(device)
                with torch.no_grad():
                    self._net(X_train_t[:1].to(device))
            except RuntimeError:
                logger.warning("GPU forward pass failed, falling back to CPU")
                device = torch.device("cpu")
                self._net.to(device)
        logger.info("GNN training on %s", device)

        X_train_t = X_train_t.to(device)
        y_train_t = y_train_t.to(device)
        X_val_t = X_val_t.to(device)
        y_val_t = y_val_t.to(device)

        train_ds = TensorDataset(X_train_t, y_train_t)
        train_loader = DataLoader(
            train_ds,
            batch_size=self.config.batch_size,
            shuffle=True,
        )

        optimizer = torch.optim.Adam(self._net.parameters(), lr=self.config.lr)
        criterion = nn.BCELoss()

        best_val_loss = float("inf")
        patience_counter = 0
        best_state: dict[str, Any] | None = None
        val_losses: list[float] = []

        for epoch in range(self.config.n_epochs):
            # --- Train ---
            self._net.train()
            train_loss = 0.0
            n_batches = 0
            for xb, yb in train_loader:
                optimizer.zero_grad()
                pred = self._net(xb).squeeze(-1)
                loss = criterion(pred, yb)
                loss.backward()
                optimizer.step()
                train_loss += loss.item()
                n_batches += 1

            avg_train_loss = train_loss / max(n_batches, 1)

            # --- Validate ---
            self._net.eval()
            with torch.no_grad():
                val_pred = self._net(X_val_t).squeeze(-1)
                val_loss = criterion(val_pred, y_val_t).item()
            val_losses.append(val_loss)

            if val_loss < best_val_loss:
                best_val_loss = val_loss
                patience_counter = 0
                best_state = {k: v.clone() for k, v in self._net.state_dict().items()}
            else:
                patience_counter += 1

            if verbose and (epoch + 1) % 10 == 0:
                logger.info(
                    "GNN epoch %d/%d: train=%.4f, val=%.4f",
                    epoch + 1,
                    self.config.n_epochs,
                    avg_train_loss,
                    val_loss,
                )

            if patience_counter >= patience:
                logger.info("GNN early stopping at epoch %d", epoch + 1)
                break

        # Restore best weights
        if best_state is not None:
            self._net.load_state_dict(best_state)

        self._fitted = True
        self._net.eval()
        self._net.to("cpu")

        logger.info(
            "GNN training complete: %d samples, %d epochs, best_val=%.4f",
            n_train,
            epoch + 1,  # noqa: F821 (loop variable)
            best_val_loss,
        )
        return val_losses

    # ------------------------------------------------------------------
    # Prediction
    # ------------------------------------------------------------------

    def predict_proba(self, X_seq: np.ndarray) -> float | np.ndarray:
        """Predict probabilities from multi-asset feature sequences.

        Parameters
        ----------
        X_seq : np.ndarray
            ``(n_assets, lookback, features)`` for a single sample, or
            ``(B, n_assets, lookback, features)`` for a batch.

        Returns
        -------
        float | np.ndarray
            Scalar probability for single sample, or ``(B,)`` array.

        Raises
        ------
        RuntimeError
            If the model has not been trained.
        """
        _check_torch()
        if not self._fitted:
            raise RuntimeError("GNNCryptoModel has not been trained. Call fit() first.")

        single = X_seq.ndim == 3  # (N, L, F) -- single sample
        if single:
            X_seq = X_seq[np.newaxis, ...]  # (1, N, L, F)

        self._net.eval()
        with torch.no_grad():
            x = torch.from_numpy(X_seq.astype(np.float32))
            x = torch.nan_to_num(x, nan=0.0)
            probs = self._net(x).squeeze(-1).cpu().numpy()

        return float(probs[0]) if single else probs

    def predict_single(self, X_seq: np.ndarray) -> float:
        """Predict a single probability from a ``(n_assets, L, F)`` array.

        Convenience wrapper for DirichletStacker integration.
        """
        prob = self.predict_proba(X_seq)
        if isinstance(prob, np.ndarray):
            return float(prob.item())
        return float(prob)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self, path: str) -> None:
        """Save model to directory.

        Creates ``gnn_model.pt`` (state dict) and ``config.json`` (metadata).

        Parameters
        ----------
        path : str
            Directory path. Created if it does not exist.
        """
        _check_torch()
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        # adj_init.npy is a RESIDUAL extra file (brief: multi-file sites don't
        # force into the 2-file helper) — written FIRST, atomic on its own
        # via atomic_write_bytes, and its hash stamped into meta as
        # "adj_init_sha256" BEFORE the pair commit below. Ordering analysis:
        # a crash after this write but before the config commit leaves a NEW
        # adj_init.npy beside an OLD config still carrying the OLD adj_init
        # hash — loud mismatch at load (below). A crash between the config
        # commit and the gnn_model.pt rename is caught by the PRIMARY
        # (gnn_model) hash check. So every crash state is loud-or-consistent;
        # only a legacy config (no adj_init_sha256 key) takes the documented
        # one-shot legacy branch, same accepted class as #2101's transition.
        adj_init_sha256: str | None = None
        if self._net._adj_init is not None:
            buf = io.BytesIO()
            np.save(buf, self._net._adj_init.cpu().numpy())
            adj_init_bytes = buf.getvalue()
            adj_init_sha256 = hashlib.sha256(adj_init_bytes).hexdigest()
            atomic_write_bytes(save_dir / "adj_init.npy", adj_init_bytes)

        meta = {
            "input_dim": self.input_dim,
            "fitted": self._fitted,
            **asdict(self.config),
        }
        if adj_init_sha256 is not None:
            meta["adj_init_sha256"] = adj_init_sha256

        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._net.state_dict(), save_dir / "gnn_model.pt", meta, save_dir / "config.json"
        )

    @classmethod
    def load(cls, path: str) -> GNNCryptoModel:
        """Load model from directory.

        Parameters
        ----------
        path : str
            Directory containing ``gnn_model.pt`` and ``config.json``.

        Returns
        -------
        GNNCryptoModel
            Loaded model with weights restored.
        """
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "gnn_model.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"gnn_model checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and gnn_model.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        adj_path = load_dir / "adj_init.npy"
        expected_adj_init_sha256 = meta.get("adj_init_sha256")
        if expected_adj_init_sha256 is not None and adj_path.exists():
            actual_adj_init_sha256 = sha256_file(adj_path)
            if actual_adj_init_sha256 != expected_adj_init_sha256:
                raise CheckpointIntegrityError(
                    f"gnn_model checkpoint at {load_dir}: adj_init_sha256 mismatch "
                    f"(config expects {expected_adj_init_sha256}, weights file hashes "
                    f"to {actual_adj_init_sha256}) — config.json and adj_init.npy come "
                    "from different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before adj_init_sha256 existed, or no
        # adjacency init was saved — load as before.

        config = GNNConfig(
            lookback=meta.get("lookback", 30),
            n_assets=meta.get("n_assets", 10),
            hidden_dim=meta.get("hidden_dim", 32),
            n_gnn_layers=meta.get("n_gnn_layers", 2),
            n_temporal_layers=meta.get("n_temporal_layers", 1),
            dropout=meta.get("dropout", 0.1),
            correlation_window=meta.get("correlation_window", 30),
            learn_adjacency=meta.get("learn_adjacency", True),
            node_embed_dim=meta.get("node_embed_dim", 16),
            n_epochs=meta.get("n_epochs", 50),
            batch_size=meta.get("batch_size", 32),
            lr=meta.get("lr", 1e-3),
            target_asset=meta.get("target_asset", "BTC"),
            asset_names=meta.get("asset_names", []),
        )

        model = cls(input_dim=meta["input_dim"], config=config)

        # Restore adjacency init if saved
        if adj_path.exists():
            adj_init = np.load(str(adj_path))
            model._net.set_adj_init(adj_init)

        model._net.load_state_dict(
            torch.load(
                weights_path,
                weights_only=True,
                map_location="cpu",
            ),
        )
        model._fitted = meta.get("fitted", True)
        return model
