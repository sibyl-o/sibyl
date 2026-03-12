"""Learned sparse attention for feature importance (TabNet-style).

Sequential attention mechanism that learns which features to focus on
at each decision step. Uses sparsemax (Euclidean projection onto the
probability simplex) instead of softmax for true sparsity.

    M(step) = sparsemax(P(step) * h(a(step)))
    P(step+1) = P(step) * (relaxation - M(step))

Reference:
    Arik, S.O. & Pfister, T. (2021). "TabNet: Attentive Interpretable
    Tabular Learning." AAAI 35(8), 6679-6687.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    """Raise ImportError if torch is not available."""
    if torch is None:
        raise ImportError(
            "AttentionFeatureSelector requires PyTorch. "
            "Install with: pip install 'sibyl[deep]'"
        )


# ---------------------------------------------------------------------------
# Config / Result
# ---------------------------------------------------------------------------


@dataclass
class AttentionSelectorConfig:
    """Configuration for TabNet-style attention feature selection."""

    n_steps: int = 3
    relaxation_factor: float = 1.5
    hidden_dim: int = 64
    n_epochs: int = 100
    lr: float = 1e-3
    top_k: int | None = None


@dataclass(frozen=True)
class AttentionResult:
    """Result of attention-based feature selection."""

    selected_features: list[int]
    feature_masks: np.ndarray  # (n_steps, n_features)
    importances: np.ndarray  # (n_features,)


# ---------------------------------------------------------------------------
# Sparsemax
# ---------------------------------------------------------------------------


def _sparsemax(z: "torch.Tensor") -> "torch.Tensor":
    """Euclidean projection onto the probability simplex.

    Sorts *z* descending, finds the threshold index *k* where the
    cumulative sum exceeds 1, then clips ``z - tau`` at zero.
    """
    sorted_z, _ = z.sort(dim=-1, descending=True)
    cumsum = sorted_z.cumsum(dim=-1)
    k = torch.arange(1, z.size(-1) + 1, device=z.device, dtype=z.dtype)
    support = sorted_z - (cumsum - 1.0) / k > 0
    # k_z: number of elements in the support (per row)
    k_z = support.sum(dim=-1, keepdim=True).clamp(min=1)
    # gather cumulative sum at position k_z - 1
    tau_num = cumsum.gather(-1, (k_z - 1).long()) - 1.0
    tau = tau_num / k_z
    return torch.clamp(z - tau, min=0.0)


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------


class _AttentionNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Multi-step attention network with sparsemax masking."""

    def __init__(
        self,
        n_features: int,
        n_steps: int,
        relaxation_factor: float,
        hidden_dim: int,
    ) -> None:
        _check_torch()
        super().__init__()
        self.n_features = n_features
        self.n_steps = n_steps
        self.relaxation_factor = relaxation_factor

        # Per-step attention layers
        self.attn_fcs = nn.ModuleList()
        self.bns = nn.ModuleList()
        for _ in range(n_steps):
            self.attn_fcs.append(
                nn.Sequential(
                    nn.Linear(n_features, hidden_dim),
                    nn.ReLU(),
                    nn.Linear(hidden_dim, n_features),
                )
            )
            self.bns.append(nn.BatchNorm1d(n_features))

        # Per-step output heads
        self.step_heads = nn.ModuleList(
            [nn.Linear(n_features, 1) for _ in range(n_steps)]
        )

    def forward(
        self, x: "torch.Tensor"
    ) -> tuple["torch.Tensor", list["torch.Tensor"]]:
        """Return (logits, masks) where masks is a list of per-step masks."""
        batch = x.size(0)
        prior_scales = torch.ones(batch, self.n_features, device=x.device)
        output = torch.zeros(batch, 1, device=x.device)
        masks: list[torch.Tensor] = []

        for i in range(self.n_steps):
            h = self.bns[i](self.attn_fcs[i](x))
            a = h * prior_scales
            m = _sparsemax(a)
            masks.append(m)
            prior_scales = prior_scales * (self.relaxation_factor - m)
            masked_x = m * x
            output = output + self.step_heads[i](masked_x)

        return output.squeeze(-1), masks


# ---------------------------------------------------------------------------
# Public selector
# ---------------------------------------------------------------------------


class AttentionFeatureSelector:
    """TabNet-style attention feature selector.

    Trains a small multi-step attention network to learn which input
    features are most predictive, then selects features by aggregated
    attention weight.

    Parameters:
        config: Optional configuration dataclass.
    """

    def __init__(self, config: AttentionSelectorConfig | None = None) -> None:
        self.config = config or AttentionSelectorConfig()
        self._importances: np.ndarray | None = None
        self._selected: list[int] | None = None

    # -- public API --------------------------------------------------------

    def fit(self, X: np.ndarray, y: np.ndarray) -> AttentionResult:
        """Train attention network and extract feature importances."""
        _check_torch()
        cfg = self.config
        n_samples, n_features = X.shape

        X_t = torch.tensor(X, dtype=torch.float32)
        y_t = torch.tensor(y, dtype=torch.float32)

        net = _AttentionNetwork(
            n_features=n_features,
            n_steps=cfg.n_steps,
            relaxation_factor=cfg.relaxation_factor,
            hidden_dim=cfg.hidden_dim,
        )
        optimizer = torch.optim.Adam(net.parameters(), lr=cfg.lr)
        loss_fn = nn.BCEWithLogitsLoss()

        net.train()
        for epoch in range(cfg.n_epochs):
            optimizer.zero_grad()
            logits, _ = net(X_t)
            loss = loss_fn(logits, y_t)
            loss.backward()
            optimizer.step()

        # Extract attention masks
        net.eval()
        with torch.no_grad():
            _, masks = net(X_t)

        mask_np = np.stack([m.numpy() for m in masks])  # (n_steps, n_samples, n_feat)
        agg = mask_np.sum(axis=0).mean(axis=0)  # (n_features,)
        agg = agg / (agg.sum() + 1e-12)

        # Select features
        if cfg.top_k is not None:
            indices = np.argsort(agg)[::-1][: cfg.top_k].tolist()
        else:
            indices = np.where(agg > agg.mean())[0].tolist()
        if not indices:
            indices = [int(np.argmax(agg))]

        # Per-step masks averaged over samples: (n_steps, n_features)
        step_masks = mask_np.mean(axis=1)

        self._importances = agg
        self._selected = sorted(indices)

        result = AttentionResult(
            selected_features=self._selected,
            feature_masks=step_masks,
            importances=agg,
        )
        logger.info(
            "AttentionFeatureSelector selected %d / %d features",
            len(self._selected),
            n_features,
        )
        return result

    def transform(self, X: np.ndarray) -> np.ndarray:
        """Reduce *X* to the selected feature columns."""
        if self._selected is None:
            raise RuntimeError("Must call fit() first")
        return X[:, self._selected]

    def fit_transform(self, X: np.ndarray, y: np.ndarray) -> np.ndarray:
        """Fit then transform in one call."""
        self.fit(X, y)
        return self.transform(X)

    @property
    def importances(self) -> np.ndarray | None:
        """Aggregated per-feature importance scores (set after fit)."""
        return self._importances
