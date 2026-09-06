"""GNN matchup model for cross-asset dependency and team network graphs.

Unified graph neural network supporting two domain-aware graph construction
strategies:

- **correlation**: Builds edges from a return-correlation matrix (crypto,
  equities). Edges connect assets whose absolute correlation exceeds a
  configurable threshold.
- **matchup**: Builds edges from head-to-head game history (MLB, NHL, NFL).
  Edge weights reflect recency-weighted frequency of matchups.

The model uses multi-head Graph Attention (GAT) layers -- implemented in
pure PyTorch without a PyG dependency -- with sparse ``(2, E)`` edge
index format.  Small graphs (10-50 nodes), so dense softmax over
neighbors is acceptable.

Based on:
    Velickovic et al. (2018). "Graph Attention Networks." ICLR 2018.
    Wu et al. (2020). "MTGNN." NeurIPS 2020.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import (
    CheckpointIntegrityError,
    atomic_checkpoint_save,
    atomic_torch_save,
    sha256_file,
)

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
    import torch.nn.functional as F  # noqa: N812
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]

try:
    import pandas as pd
except ImportError:
    pd = None  # type: ignore[assignment]

try:
    from sibyl.learning.device import get_device
except ImportError:

    def get_device(memory_required_mb: int = 0) -> Any:  # type: ignore[misc]
        """Fallback when learning.device unavailable."""
        if torch is not None and torch.cuda.is_available():
            return torch.device("cuda")
        return torch.device("cpu") if torch is not None else "cpu"


_VALID_GRAPH_TYPES = {"correlation", "matchup", "custom"}

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    """Raise ImportError if PyTorch is not available."""
    if torch is None:
        raise ImportError(
            "GNNMatchupModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GNNMatchupConfig:
    """Configuration for the GNN matchup model.

    Parameters
    ----------
    hidden_dim : int
        Hidden dimension for GAT layers and output head.
    n_layers : int
        Number of GAT message-passing layers.
    n_heads : int
        Number of attention heads per GAT layer.
    dropout : float
        Dropout probability.
    graph_type : str
        Default graph construction method: ``"correlation"``,
        ``"matchup"``, or ``"custom"``.
    correlation_threshold : float
        Minimum absolute correlation to create an edge (correlation mode).
    learning_rate : float
        Adam learning rate.
    n_epochs : int
        Maximum training epochs.
    """

    hidden_dim: int = 64
    n_layers: int = 3
    n_heads: int = 4
    dropout: float = 0.1
    graph_type: str = "correlation"
    correlation_threshold: float = 0.3
    learning_rate: float = 1e-3
    n_epochs: int = 50


# ---------------------------------------------------------------------------
# GAT layer (pure PyTorch, no PyG)
# ---------------------------------------------------------------------------


class _GATLayer(_BaseModule):  # type: ignore[valid-type, misc]
    """Multi-head graph attention layer.

    For each edge ``(i, j)``, computes an attention coefficient:

        e_ij = LeakyReLU( a^T [W h_i || W h_j] )

    Coefficients are softmax-normalised per node, and neighbour messages
    are aggregated with learned attention weights.

    Parameters
    ----------
    in_dim : int
        Input feature dimension.
    out_dim : int
        Output feature dimension *per head*.
    n_heads : int
        Number of attention heads.
    dropout : float
        Dropout on attention coefficients.
    """

    def __init__(
        self,
        in_dim: int,
        out_dim: int,
        n_heads: int = 4,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.n_heads = n_heads
        self.out_dim = out_dim

        # Linear projection per head: in_dim -> out_dim
        self.W = nn.Linear(in_dim, n_heads * out_dim, bias=False)

        # Attention vectors (one per head): 2*out_dim -> 1
        self.attn = nn.Parameter(torch.empty(n_heads, 2 * out_dim))
        nn.init.xavier_uniform_(self.attn.view(n_heads, -1))

        self.leaky_relu = nn.LeakyReLU(0.2)
        self.dropout = nn.Dropout(dropout)

        # Output projection: concat all heads -> out_dim
        self.proj = nn.Linear(n_heads * out_dim, out_dim)

    def forward(self, x: torch.Tensor, edge_index: torch.Tensor) -> torch.Tensor:
        """Forward pass.

        Parameters
        ----------
        x : torch.Tensor
            Node features ``(N, in_dim)``.
        edge_index : torch.Tensor
            ``(2, E)`` edge index (source, target).

        Returns
        -------
        torch.Tensor
            Updated node features ``(N, out_dim)``.
        """
        N = x.size(0)
        E = edge_index.size(1)

        # Project and reshape: (N, n_heads, out_dim)
        h = self.W(x).view(N, self.n_heads, self.out_dim)

        # Handle empty graph -- no edges means no aggregation
        if E == 0:
            result: torch.Tensor = self.proj(h.reshape(N, -1))
            return result

        src, tgt = edge_index[0], edge_index[1]

        # Gather source and target features for each edge
        h_src = h[src]  # (E, n_heads, out_dim)
        h_tgt = h[tgt]  # (E, n_heads, out_dim)

        # Concatenate and compute attention logits
        edge_feat = torch.cat([h_src, h_tgt], dim=-1)  # (E, n_heads, 2*out_dim)
        # attn: (n_heads, 2*out_dim) -> einsum -> (E, n_heads)
        e = (edge_feat * self.attn.unsqueeze(0)).sum(dim=-1)  # (E, n_heads)
        e = self.leaky_relu(e)

        # Softmax per target node: group by tgt
        # Use scatter approach: subtract max for stability, exp, scatter sum
        e_max = torch.zeros(N, self.n_heads, device=x.device)
        e_max.scatter_reduce_(
            0, tgt.unsqueeze(-1).expand_as(e), e, reduce="amax", include_self=False
        )
        e_stable = e - e_max[tgt]
        alpha = torch.exp(e_stable)

        # Sum of exp per target node
        alpha_sum = torch.zeros(N, self.n_heads, device=x.device)
        alpha_sum.scatter_add_(0, tgt.unsqueeze(-1).expand_as(alpha), alpha)
        alpha = alpha / (alpha_sum[tgt] + 1e-10)
        alpha = self.dropout(alpha)

        # Weighted aggregation: for each target node, sum alpha * h_src
        out = torch.zeros(N, self.n_heads, self.out_dim, device=x.device)
        weighted = h_src * alpha.unsqueeze(-1)  # (E, n_heads, out_dim)
        tgt_expanded = tgt.view(-1, 1, 1).expand_as(weighted)
        out.scatter_add_(0, tgt_expanded, weighted)

        # Concat heads and project
        out = out.reshape(N, -1)  # (N, n_heads * out_dim)
        final: torch.Tensor = self.proj(out)
        return final


# ---------------------------------------------------------------------------
# Multi-layer GNN encoder
# ---------------------------------------------------------------------------


class _GNNEncoder(_BaseModule):  # type: ignore[valid-type, misc]
    """Multi-layer GAT encoder.

    Stacks :class:`_GATLayer` with ReLU activation and dropout between layers.

    Parameters
    ----------
    input_dim : int
        Input feature dimension.
    hidden_dim : int
        Hidden dimension (per-head output, also final output dim).
    n_layers : int
        Number of GAT layers.
    n_heads : int
        Number of attention heads per layer.
    dropout : float
        Dropout probability.
    """

    def __init__(
        self,
        input_dim: int,
        hidden_dim: int,
        n_layers: int = 3,
        n_heads: int = 4,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        layers: list[Any] = []

        # First layer: input_dim -> hidden_dim
        layers.append(_GATLayer(input_dim, hidden_dim, n_heads, dropout))

        # Subsequent layers: hidden_dim -> hidden_dim
        for _ in range(n_layers - 1):
            layers.append(_GATLayer(hidden_dim, hidden_dim, n_heads, dropout))

        self.layers = nn.ModuleList(layers)
        self.dropout = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor, edge_index: torch.Tensor) -> torch.Tensor:
        """Forward pass through all GAT layers.

        Parameters
        ----------
        x : torch.Tensor
            Node features ``(N, input_dim)``.
        edge_index : torch.Tensor
            ``(2, E)`` edge index.

        Returns
        -------
        torch.Tensor
            Node embeddings ``(N, hidden_dim)``.
        """
        for layer in self.layers:
            x = layer(x, edge_index)
            x = F.relu(x)
            x = self.dropout(x)
        return x


# ---------------------------------------------------------------------------
# Public model
# ---------------------------------------------------------------------------


class GNNMatchupModel:
    """Domain-agnostic GNN for node-level binary prediction.

    Supports two graph construction strategies:

    - **correlation** (crypto, equities): edges from return-correlation
      matrix thresholded by ``config.correlation_threshold``.
    - **matchup** (sports): edges from head-to-head game history,
      weighted by recency.

    Parameters
    ----------
    config : GNNMatchupConfig | None
        Model configuration.  Defaults to :class:`GNNMatchupConfig`.

    Examples
    --------
    >>> model = GNNMatchupModel()
    >>> edge_index = model.build_graph(returns, method="correlation")
    >>> model.fit(node_features, edge_index, labels)  # doctest: +SKIP
    """

    def __init__(self, config: GNNMatchupConfig | None = None) -> None:
        _check_torch()
        self.config = config or GNNMatchupConfig()
        self._encoder: Any = None
        self._classifier: Any = None
        self._input_dim: int | None = None
        self._fitted = False
        self._device = get_device()

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def is_fitted(self) -> bool:
        """Whether the model has been trained."""
        return self._fitted

    # ------------------------------------------------------------------
    # Graph construction
    # ------------------------------------------------------------------

    def build_graph(
        self, data: np.ndarray, method: str | None = None
    ) -> tuple[np.ndarray, np.ndarray]:
        """Build a graph from data using the specified method.

        Parameters
        ----------
        data : np.ndarray
            For ``"correlation"``: returns matrix ``(T, N)`` with T time
            steps and N assets.  For ``"matchup"``: not used directly
            (use :meth:`build_matchup_graph` instead).
        method : str | None
            Graph construction method.  Defaults to
            ``config.graph_type``.

        Returns
        -------
        tuple[np.ndarray, np.ndarray]
            ``(edge_index, edge_weights)`` where edge_index is ``(2, E)``
            and edge_weights is ``(E,)``.
        """
        method = method or self.config.graph_type
        if method not in _VALID_GRAPH_TYPES:
            raise ValueError(f"Unknown graph_type '{method}'. Must be one of {_VALID_GRAPH_TYPES}")

        if method == "correlation":
            return self._build_correlation_edges(data)
        if method == "matchup":
            raise ValueError("Use build_matchup_graph() for matchup graphs.")
        # custom -- return fully connected (no self-loops)
        n_nodes = data.shape[1] if data.ndim == 2 else data.shape[0]
        src, tgt = [], []
        for i in range(n_nodes):
            for j in range(n_nodes):
                if i != j:
                    src.append(i)
                    tgt.append(j)
        edge_index = np.array([src, tgt], dtype=np.int64)
        weights = np.ones(edge_index.shape[1], dtype=np.float32)
        return edge_index, weights

    def _build_correlation_edges(self, returns: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Build edges from a correlation matrix.

        Parameters
        ----------
        returns : np.ndarray
            ``(T, N)`` return matrix.

        Returns
        -------
        tuple[np.ndarray, np.ndarray]
            ``(edge_index, edge_weights)``.
        """
        if returns.ndim != 2:
            raise ValueError(f"returns must be 2D (T, N), got shape {returns.shape}")

        # Compute correlation matrix
        corr = np.corrcoef(returns, rowvar=False)  # (N, N)
        # Handle NaN from constant columns
        corr = np.nan_to_num(corr, nan=0.0)

        threshold = self.config.correlation_threshold
        n = corr.shape[0]

        src, tgt, weights = [], [], []
        for i in range(n):
            for j in range(n):
                if i != j and abs(corr[i, j]) > threshold:
                    src.append(i)
                    tgt.append(j)
                    weights.append(abs(float(corr[i, j])))

        if not src:
            edge_index = np.zeros((2, 0), dtype=np.int64)
            edge_weights = np.zeros(0, dtype=np.float32)
        else:
            edge_index = np.array([src, tgt], dtype=np.int64)
            edge_weights = np.array(weights, dtype=np.float32)

        return edge_index, edge_weights

    def build_correlation_graph(
        self, returns: np.ndarray, tickers: list[str]
    ) -> tuple[np.ndarray, list[str]]:
        """Build a correlation graph from asset returns.

        Convenience method that pairs edge construction with ticker labels.

        Parameters
        ----------
        returns : np.ndarray
            ``(T, N)`` return matrix, columns aligned with *tickers*.
        tickers : list[str]
            Asset identifiers, length N.

        Returns
        -------
        tuple[np.ndarray, list[str]]
            ``(edge_index, tickers)`` -- edge_index is ``(2, E)``.
        """
        edge_index, _ = self._build_correlation_edges(returns)
        return edge_index, list(tickers)

    def build_matchup_graph(
        self,
        teams: list[str],
        matchup_history: Any,
    ) -> tuple[np.ndarray, list[str]]:
        """Build a graph from head-to-head game history.

        Creates bidirectional edges between teams that have played each
        other. Edge weights are recency-weighted counts: more recent
        games contribute more.

        Parameters
        ----------
        teams : list[str]
            Ordered team identifiers (node labels).
        matchup_history : pd.DataFrame
            Must contain columns ``"home_team"``, ``"away_team"``, and
            optionally ``"game_date"`` (for recency weighting).  Each
            row is one game.

        Returns
        -------
        tuple[np.ndarray, list[str]]
            ``(edge_index, teams)`` -- edge_index is ``(2, E)``.
        """
        if pd is None:
            raise ImportError("build_matchup_graph requires pandas")

        team_to_idx = {t: i for i, t in enumerate(teams)}

        src, tgt = [], []

        # Compute recency weights if game_date present
        has_date = "game_date" in matchup_history.columns
        if has_date:
            dates = pd.to_datetime(matchup_history["game_date"])
            max_date = dates.max()
            # Exponential decay: half-life of 180 days
            days_ago = (max_date - dates).dt.days.values.astype(np.float64)
            decay = np.exp(-0.693 * days_ago / 180.0)
        else:
            decay = np.ones(len(matchup_history), dtype=np.float64)

        # Aggregate edge weights
        edge_weights_map: dict[tuple[int, int], float] = {}

        for idx in range(len(matchup_history)):
            row = matchup_history.iloc[idx]
            home = row["home_team"]
            away = row["away_team"]
            if home not in team_to_idx or away not in team_to_idx:
                continue
            hi, ai = team_to_idx[home], team_to_idx[away]
            w = float(decay[idx])
            # Bidirectional edges
            edge_weights_map[(hi, ai)] = edge_weights_map.get((hi, ai), 0.0) + w
            edge_weights_map[(ai, hi)] = edge_weights_map.get((ai, hi), 0.0) + w

        for s, t in edge_weights_map:
            src.append(s)
            tgt.append(t)

        if not src:
            edge_index = np.zeros((2, 0), dtype=np.int64)
        else:
            edge_index = np.array([src, tgt], dtype=np.int64)

        return edge_index, list(teams)

    # ------------------------------------------------------------------
    # Model initialisation
    # ------------------------------------------------------------------

    def _init_model(self, input_dim: int) -> None:
        """Lazily create the encoder and classifier."""
        self._input_dim = input_dim
        cfg = self.config
        self._encoder = _GNNEncoder(
            input_dim=input_dim,
            hidden_dim=cfg.hidden_dim,
            n_layers=cfg.n_layers,
            n_heads=cfg.n_heads,
            dropout=cfg.dropout,
        )
        self._classifier = nn.Sequential(
            nn.Linear(cfg.hidden_dim, cfg.hidden_dim // 2),
            nn.ReLU(),
            nn.Dropout(cfg.dropout),
            nn.Linear(cfg.hidden_dim // 2, 1),
        )

    # ------------------------------------------------------------------
    # Training
    # ------------------------------------------------------------------

    def fit(
        self,
        node_features: np.ndarray,
        edge_index: np.ndarray,
        labels: np.ndarray,
        *,
        val_frac: float = 0.2,
        patience: int = 5,
    ) -> dict[str, list[float]]:
        """Train the GNN on node features and graph structure.

        Parameters
        ----------
        node_features : np.ndarray
            ``(N, D)`` node feature matrix.
        edge_index : np.ndarray
            ``(2, E)`` edge index.
        labels : np.ndarray
            ``(N,)`` binary labels per node.
        val_frac : float
            Fraction of nodes for validation (random split).
        patience : int
            Early-stopping patience.

        Returns
        -------
        dict[str, list[float]]
            ``{"train_loss": [...], "val_loss": [...]}``.
        """
        _check_torch()
        torch.manual_seed(42)

        N, D = node_features.shape
        self._init_model(D)

        # Device
        device = self._device
        if hasattr(device, "type") and device.type in ("cuda", "mps"):
            try:
                self._encoder.to(device)  # type: ignore[union-attr]
                self._classifier.to(device)  # type: ignore[union-attr]
            except RuntimeError:
                logger.warning("GPU placement failed, falling back to CPU")
                device = torch.device("cpu")
                self._encoder.to(device)  # type: ignore[union-attr]
                self._classifier.to(device)  # type: ignore[union-attr]

        x = torch.from_numpy(node_features.astype(np.float32)).to(device)
        x = torch.nan_to_num(x, nan=0.0)
        ei = torch.from_numpy(edge_index.astype(np.int64)).to(device)
        y = torch.from_numpy(labels.astype(np.float32)).to(device)

        # Train/val split (random)
        n_val = max(1, int(N * val_frac))
        perm = torch.randperm(N)
        val_mask = torch.zeros(N, dtype=torch.bool)
        val_mask[perm[:n_val]] = True
        train_mask = ~val_mask

        # Optimiser
        params = list(self._encoder.parameters()) + list(  # type: ignore[union-attr]
            self._classifier.parameters()  # type: ignore[union-attr]
        )
        optimizer = torch.optim.Adam(params, lr=self.config.learning_rate)
        criterion = nn.BCEWithLogitsLoss()

        best_val_loss = float("inf")
        patience_counter = 0
        best_encoder_state: dict[str, Any] | None = None
        best_cls_state: dict[str, Any] | None = None
        train_losses: list[float] = []
        val_losses: list[float] = []

        for epoch in range(self.config.n_epochs):
            # --- Train ---
            self._encoder.train()  # type: ignore[union-attr]
            self._classifier.train()  # type: ignore[union-attr]
            optimizer.zero_grad()

            h = self._encoder(x, ei)  # type: ignore[misc]
            logits = self._classifier(h).squeeze(-1)  # type: ignore[misc]

            loss = criterion(logits[train_mask], y[train_mask])
            loss.backward()
            optimizer.step()
            train_losses.append(loss.item())

            # --- Val ---
            self._encoder.eval()  # type: ignore[union-attr]
            self._classifier.eval()  # type: ignore[union-attr]
            with torch.no_grad():
                h_v = self._encoder(x, ei)  # type: ignore[misc]
                logits_v = self._classifier(h_v).squeeze(-1)  # type: ignore[misc]
                val_loss = criterion(logits_v[val_mask], y[val_mask]).item()
            val_losses.append(val_loss)

            if val_loss < best_val_loss:
                best_val_loss = val_loss
                patience_counter = 0
                best_encoder_state = {
                    k: v.clone()
                    for k, v in self._encoder.state_dict().items()  # type: ignore[union-attr]
                }
                best_cls_state = {
                    k: v.clone()
                    for k, v in self._classifier.state_dict().items()  # type: ignore[union-attr]
                }
            else:
                patience_counter += 1

            if patience_counter >= patience:
                logger.info("GNNMatchup early stopping at epoch %d", epoch + 1)
                break

        # Restore best weights
        if best_encoder_state is not None:
            self._encoder.load_state_dict(best_encoder_state)  # type: ignore[union-attr]
        if best_cls_state is not None:
            self._classifier.load_state_dict(best_cls_state)  # type: ignore[union-attr]

        self._fitted = True
        self._encoder.eval()  # type: ignore[union-attr]
        self._classifier.eval()  # type: ignore[union-attr]
        self._encoder.to("cpu")  # type: ignore[union-attr]
        self._classifier.to("cpu")  # type: ignore[union-attr]

        logger.info(
            "GNNMatchup training complete: %d nodes, %d edges, %d epochs, best_val=%.4f",
            N,
            edge_index.shape[1],
            epoch + 1,  # noqa: F821
            best_val_loss,
        )
        return {"train_loss": train_losses, "val_loss": val_losses}

    # ------------------------------------------------------------------
    # Prediction
    # ------------------------------------------------------------------

    def predict_proba(
        self,
        node_features: np.ndarray,
        edge_index: np.ndarray,
    ) -> np.ndarray:
        """Predict probabilities for each node.

        Parameters
        ----------
        node_features : np.ndarray
            ``(N, D)`` node feature matrix.
        edge_index : np.ndarray
            ``(2, E)`` edge index.

        Returns
        -------
        np.ndarray
            ``(N,)`` probabilities in [0, 1].

        Raises
        ------
        RuntimeError
            If the model has not been trained.
        """
        _check_torch()
        if not self._fitted:
            raise RuntimeError("GNNMatchupModel has not been trained. Call fit() first.")

        x = torch.from_numpy(node_features.astype(np.float32))
        x = torch.nan_to_num(x, nan=0.0)
        ei = torch.from_numpy(edge_index.astype(np.int64))

        self._encoder.eval()  # type: ignore[union-attr]
        self._classifier.eval()  # type: ignore[union-attr]
        with torch.no_grad():
            h = self._encoder(x, ei)  # type: ignore[misc]
            logits = self._classifier(h).squeeze(-1)  # type: ignore[misc]
            probs = torch.sigmoid(logits).cpu().numpy()

        return np.asarray(probs)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self, path: str) -> None:
        """Save model to directory.

        Creates ``encoder.pt``, ``classifier.pt``, and ``config.json``.

        Parameters
        ----------
        path : str
            Directory path.  Created if it does not exist.
        """
        _check_torch()
        if not self._fitted:
            raise RuntimeError("Cannot save unfitted model.")

        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        # classifier.pt is a RESIDUAL extra file (brief: multi-file sites
        # don't force into the 2-file helper) — written FIRST, atomic on its
        # own via atomic_torch_save, whose returned hash we stamp into meta
        # as "classifier_sha256" BEFORE the pair commit below. Ordering
        # analysis: a crash after this rename but before the config commit
        # leaves a NEW classifier.pt beside an OLD config still carrying the
        # OLD classifier hash — loud mismatch at load (below). A crash
        # between the config commit and the encoder rename is caught by the
        # PRIMARY (encoder) hash check. So every crash state is
        # loud-or-consistent; only a legacy config (no classifier_sha256
        # key) takes the documented one-shot legacy branch, same accepted
        # class as #2101's transition.
        classifier_sha256 = atomic_torch_save(
            self._classifier.state_dict(),  # type: ignore[union-attr]
            save_dir / "classifier.pt",
        )

        meta = {
            "input_dim": self._input_dim,
            "fitted": self._fitted,
            "classifier_sha256": classifier_sha256,
            **asdict(self.config),
        }
        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._encoder.state_dict(),  # type: ignore[union-attr]
            save_dir / "encoder.pt",
            meta,
            save_dir / "config.json",
        )

    @classmethod
    def load(cls, path: str) -> GNNMatchupModel:
        """Load model from directory.

        Parameters
        ----------
        path : str
            Directory containing ``encoder.pt``, ``classifier.pt``,
            and ``config.json``.

        Returns
        -------
        GNNMatchupModel
            Loaded model with weights restored.
        """
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        encoder_weights_path = load_dir / "encoder.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(encoder_weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"gnn_matchup checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and encoder.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        classifier_weights_path = load_dir / "classifier.pt"
        expected_classifier_sha256 = meta.get("classifier_sha256")
        if expected_classifier_sha256 is not None:
            actual_classifier_sha256 = sha256_file(classifier_weights_path)
            if actual_classifier_sha256 != expected_classifier_sha256:
                raise CheckpointIntegrityError(
                    f"gnn_matchup checkpoint at {load_dir}: classifier_sha256 mismatch "
                    f"(config expects {expected_classifier_sha256}, weights file hashes "
                    f"to {actual_classifier_sha256}) — config.json and classifier.pt come "
                    "from different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before classifier_sha256 existed — load as before.

        config = GNNMatchupConfig(
            hidden_dim=meta.get("hidden_dim", 64),
            n_layers=meta.get("n_layers", 3),
            n_heads=meta.get("n_heads", 4),
            dropout=meta.get("dropout", 0.1),
            graph_type=meta.get("graph_type", "correlation"),
            correlation_threshold=meta.get("correlation_threshold", 0.3),
            learning_rate=meta.get("learning_rate", 1e-3),
            n_epochs=meta.get("n_epochs", 50),
        )

        model = cls(config=config)
        input_dim = meta["input_dim"]
        model._init_model(input_dim)

        model._encoder.load_state_dict(  # type: ignore[union-attr]
            torch.load(
                encoder_weights_path,
                weights_only=True,
                map_location="cpu",
            ),
        )
        model._classifier.load_state_dict(  # type: ignore[union-attr]
            torch.load(
                classifier_weights_path,
                weights_only=True,
                map_location="cpu",
            ),
        )
        model._fitted = meta.get("fitted", True)
        return model
