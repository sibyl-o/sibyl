"""Multi-task cross-domain learning with shared transformer backbone.

Shared transformer backbone processes features from any domain via
per-domain input projections. Per-domain classification heads produce
binary probabilities. Domain-weighted loss balances learning across
domains with different dataset sizes.

Based on: Caruana 1997 "Multitask Learning", Ruder 2017 overview.

Architecture:
    Per-domain input projection:
      crypto (197) -> Linear(197, D)  -+
      nfl    (418) -> Linear(418, D)   +-> shared_dim D
      mlb    (151) -> Linear(151, D)   |
      nhl    (89)  -> Linear(89, D)   -+
                                        |
    Shared backbone: 2-3 TransformerEncoder layers (shared weights)
                                        |
    Per-domain heads:
      crypto_head: Linear(D, 1) -> Sigmoid
      nfl_head:    Linear(D, 1) -> Sigmoid
      ...

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import CheckpointIntegrityError, atomic_checkpoint_save, sha256_file

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
    import torch.nn.functional as F
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    """Raise ImportError if torch is not available."""
    if torch is None:
        raise ImportError(
            "MultiTaskModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


def _get_device() -> Any:
    """Get device, preferring centralized DeviceManager."""
    try:
        from sibyl.learning.device import get_device

        return get_device()
    except Exception:
        if torch is not None and torch.cuda.is_available():
            return torch.device("cuda")
        return torch.device("cpu") if torch is not None else "cpu"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class MultiTaskConfig:
    """Configuration for multi-task cross-domain model.

    Attributes:
        shared_dim: D -- shared representation dimension after projection.
        n_layers: Number of TransformerEncoder layers in shared backbone.
        n_heads: Attention heads (must divide shared_dim evenly).
        d_ff: Feed-forward hidden dimension inside transformer layers.
        dropout: Dropout probability for projections, heads, and backbone.
        n_epochs: Maximum training epochs.
        batch_size: Mini-batch size per domain per epoch.
        lr: AdamW learning rate.
        domain_weights: Per-domain loss weights. Auto-computed (inverse
            dataset size, normalized) when empty.
        freeze_backbone: If True, freeze shared backbone on construction.
            Useful for transfer-learning fine-tuning of heads only.
    """

    shared_dim: int = 128
    n_layers: int = 2
    n_heads: int = 4
    d_ff: int = 256
    dropout: float = 0.1
    n_epochs: int = 50
    batch_size: int = 32
    lr: float = 1e-3
    domain_weights: dict[str, float] = field(default_factory=dict)
    freeze_backbone: bool = False


# ---------------------------------------------------------------------------
# Network components
# ---------------------------------------------------------------------------


class _DomainProjection(_BaseModule):  # type: ignore[valid-type, misc]
    """Projects domain-specific features to shared dimension.

    Linear -> LayerNorm -> GELU -> Dropout.
    """

    def __init__(self, input_dim: int, shared_dim: int, dropout: float = 0.1):
        super().__init__()
        self.proj = nn.Sequential(
            nn.Linear(input_dim, shared_dim),
            nn.LayerNorm(shared_dim),
            nn.GELU(),
            nn.Dropout(dropout),
        )

    def forward(self, x: Any) -> Any:
        return self.proj(x)


class _DomainHead(_BaseModule):  # type: ignore[valid-type, misc]
    """Per-domain binary classification head.

    Linear(D, D//2) -> GELU -> Dropout -> Linear(D//2, 1) -> Sigmoid.
    """

    def __init__(self, shared_dim: int, dropout: float = 0.1):
        super().__init__()
        self.head = nn.Sequential(
            nn.Linear(shared_dim, shared_dim // 2),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(shared_dim // 2, 1),
            nn.Sigmoid(),
        )

    def forward(self, x: Any) -> Any:
        return self.head(x)


class _MultiTaskNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Shared transformer backbone with per-domain projections and heads.

    Forward pass: domain features -> projection -> backbone -> head -> prob.

    Args:
        domain_dims: Mapping of domain name to input feature count.
        config: MultiTaskConfig controlling architecture.
    """

    def __init__(self, domain_dims: dict[str, int], config: MultiTaskConfig):
        super().__init__()
        self.config = config

        # Per-domain input projections
        self.projections = nn.ModuleDict(
            {
                domain: _DomainProjection(dim, config.shared_dim, config.dropout)
                for domain, dim in domain_dims.items()
            }
        )

        # Shared transformer backbone
        encoder_layer = nn.TransformerEncoderLayer(
            d_model=config.shared_dim,
            nhead=config.n_heads,
            dim_feedforward=config.d_ff,
            dropout=config.dropout,
            activation="gelu",
            batch_first=True,
            norm_first=True,  # Pre-LayerNorm (more stable training)
        )
        self.backbone = nn.TransformerEncoder(
            encoder_layer,
            num_layers=config.n_layers,
        )

        # Per-domain classification heads
        self.heads = nn.ModuleDict(
            {domain: _DomainHead(config.shared_dim, config.dropout) for domain in domain_dims}
        )

    def forward(self, x: Any, domain: str) -> Any:
        """Project, pass through backbone, apply domain head.

        Args:
            x: (B, F_domain) raw features for the given domain.
            domain: Domain name matching a registered projection/head.

        Returns:
            (B, 1) probability tensor.
        """
        # Project to shared dim: (B, F) -> (B, D)
        h = self.projections[domain](x)

        # Learning C3: Backbone is TransformerEncoder but input is seq_len=1.
        # Self-attention on a single token is identity — effectively an expensive MLP.
        # TODO: Replace backbone with MLP stack, or restructure input as genuine sequence.
        h = h.unsqueeze(1)  # (B, 1, D)
        h = self.backbone(h)  # (B, 1, D)
        h = h.squeeze(1)  # (B, D)

        # Domain-specific head -> probability
        return self.heads[domain](h)

    def forward_shared(self, x: Any, domain: str) -> Any:
        """Get shared backbone representation (for analysis / transfer).

        Args:
            x: (B, F_domain) raw features.
            domain: Domain name.

        Returns:
            (B, shared_dim) representation tensor.
        """
        h = self.projections[domain](x)
        h = h.unsqueeze(1)
        h = self.backbone(h)
        return h.squeeze(1)


# ---------------------------------------------------------------------------
# Public model interface
# ---------------------------------------------------------------------------


class MultiTaskModel:
    """Multi-task cross-domain learning model.

    Trains a shared transformer backbone on data from multiple prediction
    domains simultaneously, enabling transfer of learned representations.

    Example::

        model = MultiTaskModel(
            domain_dims={"crypto": 197, "nfl": 418, "mlb": 151, "nhl": 89},
        )
        model.fit(
            domain_data={"crypto": (X_crypto, y_crypto), "nfl": (X_nfl, y_nfl)},
        )
        prob = model.predict("crypto", X_new)

    Args:
        domain_dims: Mapping of domain name to feature count.
        config: MultiTaskConfig (defaults used if None).
    """

    def __init__(
        self,
        domain_dims: dict[str, int],
        config: MultiTaskConfig | None = None,
    ) -> None:
        _check_torch()
        self._config = config or MultiTaskConfig()
        self._domain_dims = dict(domain_dims)
        self._network: Any = None
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    @property
    def domains(self) -> list[str]:
        return list(self._domain_dims.keys())

    # ------------------------------------------------------------------
    # Training
    # ------------------------------------------------------------------

    def fit(
        self,
        domain_data: dict[str, tuple[np.ndarray, np.ndarray]],
        verbose: bool = True,
    ) -> dict[str, list[float]]:
        """Train on multiple domains simultaneously.

        Each epoch iterates over all provided domains, sampling random
        mini-batches. Loss is weighted per-domain to balance datasets
        of different sizes (inverse dataset size, normalized).

        Args:
            domain_data: ``{"domain": (X, y)}`` where X is (N, F) float
                features and y is (N,) binary labels.
            verbose: Log loss every 10 epochs.

        Returns:
            Per-domain loss history: ``{"domain": [epoch_0_loss, ...]}``.
        """
        device = _get_device()

        self._network = _MultiTaskNetwork(self._domain_dims, self._config)
        self._network = self._network.to(device)

        if self._config.freeze_backbone:
            for param in self._network.backbone.parameters():
                param.requires_grad = False

        optimizer = torch.optim.AdamW(
            filter(lambda p: p.requires_grad, self._network.parameters()),
            lr=self._config.lr,
        )

        # Auto-compute domain weights (inverse dataset size, normalized)
        if self._config.domain_weights:
            weights = dict(self._config.domain_weights)
        else:
            total = sum(X.shape[0] for X, _ in domain_data.values())
            weights = {d: total / max(X.shape[0], 1) for d, (X, _) in domain_data.items()}
            w_sum = sum(weights.values())
            weights = {d: w / w_sum for d, w in weights.items()}

        # Convert numpy arrays to tensors (kept on CPU; batches moved per step)
        tensors: dict[str, tuple[Any, Any]] = {}
        for domain, (X, y) in domain_data.items():
            X_arr = np.asarray(X, dtype=np.float32)
            y_arr = np.asarray(y, dtype=np.float32)
            # Replace NaN with 0 — log warning if any NaNs found
            nan_count = int(np.isnan(X_arr).sum())
            if nan_count > 0:
                logger.warning(
                    "MultiTask domain '%s': %d NaN values in features replaced with 0",
                    domain,
                    nan_count,
                )
            X_arr = np.nan_to_num(X_arr, nan=0.0)
            tensors[domain] = (
                torch.from_numpy(X_arr),
                torch.from_numpy(y_arr).unsqueeze(-1),
            )

        loss_histories: dict[str, list[float]] = {d: [] for d in domain_data}
        self._network.train()

        for epoch in range(self._config.n_epochs):
            epoch_losses: dict[str, float] = {d: 0.0 for d in domain_data}
            epoch_counts: dict[str, int] = {d: 0 for d in domain_data}

            # Per-domain mini-batches: iterate all domains each epoch
            for domain in domain_data:
                X_t, y_t = tensors[domain]
                n_samples = X_t.size(0)
                perm = torch.randperm(n_samples)

                for i in range(0, n_samples, self._config.batch_size):
                    idx = perm[i : i + self._config.batch_size]
                    X_batch = X_t[idx].to(device)
                    y_batch = y_t[idx].to(device)

                    pred = self._network(X_batch, domain)
                    loss = F.binary_cross_entropy(pred, y_batch)

                    # Weight by domain importance
                    weighted_loss = loss * weights.get(domain, 1.0)

                    optimizer.zero_grad()
                    weighted_loss.backward()
                    # Gradient clipping to prevent exploding gradients
                    torch.nn.utils.clip_grad_norm_(self._network.parameters(), max_norm=1.0)
                    optimizer.step()

                    epoch_losses[domain] += loss.item()
                    epoch_counts[domain] += 1

            for d in domain_data:
                avg = epoch_losses[d] / max(epoch_counts[d], 1)
                loss_histories[d].append(avg)

            if verbose and (epoch + 1) % 10 == 0:
                loss_str = ", ".join(f"{d}={loss_histories[d][-1]:.4f}" for d in domain_data)
                logger.info(
                    "MultiTask epoch %d/%d: %s",
                    epoch + 1,
                    self._config.n_epochs,
                    loss_str,
                )

            # Validation: detect divergence (loss > 10x initial) and warn.
            # Tensors are CPU → GPU per batch (documented design choice: avoids
            # pinning large datasets to GPU memory when domains vary in size).
            if epoch > 0:
                for d in domain_data:
                    if (
                        loss_histories[d][0] > 0
                        and loss_histories[d][-1] > 10 * loss_histories[d][0]
                    ):
                        logger.warning(
                            "MultiTask domain '%s' loss diverging: %.4f → %.4f (epoch %d)",
                            d,
                            loss_histories[d][0],
                            loss_histories[d][-1],
                            epoch + 1,
                        )

        self._fitted = True
        return loss_histories

    # ------------------------------------------------------------------
    # Inference
    # ------------------------------------------------------------------

    def predict(self, domain: str, X: np.ndarray) -> np.ndarray:
        """Predict probabilities for a single domain.

        Args:
            domain: Domain name (must be one of the registered domains).
            X: (N, F_domain) feature matrix.

        Returns:
            (N,) probability array.

        Raises:
            RuntimeError: If model is not fitted.
            ValueError: If domain is unknown.
        """
        if not self._fitted or self._network is None:
            raise RuntimeError("MultiTaskModel not fitted")
        if domain not in self._domain_dims:
            raise ValueError(f"Unknown domain: {domain}")

        device = _get_device()
        self._network.eval()

        X_arr = np.asarray(X, dtype=np.float32)
        # Input dimension validation
        expected_dim = self._domain_dims[domain]
        if X_arr.ndim == 1:
            X_arr = X_arr.reshape(1, -1)
        if X_arr.shape[1] != expected_dim:
            raise ValueError(
                f"Domain '{domain}' expects {expected_dim} features, got {X_arr.shape[1]}"
            )
        X_arr = np.nan_to_num(X_arr, nan=0.0)
        X_t = torch.from_numpy(X_arr).to(device)
        with torch.no_grad():
            pred = self._network(X_t, domain)

        return pred.cpu().numpy().flatten()  # type: ignore[no-any-return]

    def predict_single(self, domain: str, X: np.ndarray) -> float:
        """Predict a single probability value.

        Args:
            domain: Domain name.
            X: (F_domain,) or (1, F_domain) feature vector.

        Returns:
            Scalar probability in [0, 1].
        """
        arr = X.reshape(1, -1) if X.ndim == 1 else X
        probs = self.predict(domain, arr)
        return float(probs[0])

    def get_shared_representation(self, domain: str, X: np.ndarray) -> np.ndarray:
        """Get shared backbone representation for analysis or transfer.

        Args:
            domain: Domain name.
            X: (N, F_domain) feature matrix.

        Returns:
            (N, shared_dim) representation array.

        Raises:
            RuntimeError: If model is not fitted.
        """
        if not self._fitted or self._network is None:
            raise RuntimeError("MultiTaskModel not fitted")

        device = _get_device()
        self._network.eval()

        X_arr = np.asarray(X, dtype=np.float32)
        X_arr = np.nan_to_num(X_arr, nan=0.0)
        X_t = torch.from_numpy(X_arr).to(device)
        with torch.no_grad():
            h = self._network.forward_shared(X_t, domain)
        return h.cpu().numpy()  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Backbone freeze / unfreeze for transfer learning
    # ------------------------------------------------------------------

    def freeze_backbone(self) -> None:
        """Freeze shared backbone parameters for fine-tuning heads only."""
        if self._network is not None:
            for param in self._network.backbone.parameters():
                param.requires_grad = False
            logger.info("Backbone frozen -- only heads will train")

    def unfreeze_backbone(self) -> None:
        """Unfreeze shared backbone to resume full training."""
        if self._network is not None:
            for param in self._network.backbone.parameters():
                param.requires_grad = True
            logger.info("Backbone unfrozen -- all parameters trainable")

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self, path: str) -> None:
        """Save model to a directory (config.json + model.pt).

        Args:
            path: Directory path (created if it does not exist).

        Raises:
            RuntimeError: If no network exists to save.
        """
        if self._network is None:
            raise RuntimeError("No network to save")

        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        config_data = {
            "domain_dims": self._domain_dims,
            "config": asdict(self._config),
        }
        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._network.state_dict(), save_dir / "model.pt", config_data, save_dir / "config.json"
        )
        logger.info("MultiTaskModel saved to %s", save_dir)

    @classmethod
    def load(cls, path: str) -> MultiTaskModel:
        """Load a saved model from directory.

        Args:
            path: Directory containing config.json and model.pt.

        Returns:
            Fitted MultiTaskModel ready for inference.
        """
        _check_torch()
        load_dir = Path(path)

        config_data = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "model.pt"
        expected_sha256 = config_data.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"multi_task checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and model.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        domain_dims = config_data["domain_dims"]
        config = MultiTaskConfig(**config_data["config"])

        model = cls(domain_dims, config)
        model._network = _MultiTaskNetwork(domain_dims, config)

        device = _get_device()
        state = torch.load(weights_path, map_location=device, weights_only=True)
        model._network.load_state_dict(state)
        model._network = model._network.to(device)
        model._network.eval()
        model._fitted = True

        logger.info("MultiTaskModel loaded from %s", load_dir)
        return model
