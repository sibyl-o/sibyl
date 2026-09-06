"""TabNet sequential attention prediction model.

Full TabNet encoder with shared/independent FC layers, GLU blocks, and
sparsemax attention masking. Provides interpretable feature importance
via accumulated attention masks across decision steps.

Architecture per step:
    1. AttentiveTransformer selects features via sparsemax(prior * FC(h))
    2. Selected features -> shared FC -> independent FC (GLU blocks)
    3. Aggregate step outputs; update prior scales

Reference:
    Arik, S.O. & Pfister, T. (2021). "TabNet: Attentive Interpretable
    Tabular Learning." AAAI 35(8), 6679-6687.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from sibyl.atomic_io import CheckpointIntegrityError, atomic_checkpoint_save, sha256_file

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
        raise ImportError("TabNetModel requires PyTorch. Install with: pip install 'sibyl[deep]'")


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TabNetConfig:
    """Configuration for TabNet model."""

    n_steps: int = 5
    n_shared: int = 2
    n_independent: int = 2
    hidden_dim: int = 64
    attention_dim: int = 64
    relaxation_factor: float = 1.5
    sparsity_coefficient: float = 1e-3
    learning_rate: float = 2e-2
    n_epochs: int = 100
    batch_size: int = 256


# ---------------------------------------------------------------------------
# Sparsemax
# ---------------------------------------------------------------------------


class _Sparsemax(_BaseModule):  # type: ignore[valid-type, misc]
    """Sparsemax activation (Martins & Astudillo 2016).

    Euclidean projection onto the probability simplex. Produces truly sparse
    outputs unlike softmax.
    """

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        sorted_z, _ = x.sort(dim=-1, descending=True)
        cumsum = sorted_z.cumsum(dim=-1)
        k = torch.arange(1, x.size(-1) + 1, device=x.device, dtype=x.dtype)
        support = sorted_z - (cumsum - 1.0) / k > 0
        k_z = support.sum(dim=-1, keepdim=True).clamp(min=1)
        tau_num = cumsum.gather(-1, (k_z - 1).long()) - 1.0
        tau = tau_num / k_z
        return torch.clamp(x - tau, min=0.0)


# ---------------------------------------------------------------------------
# GLU Block
# ---------------------------------------------------------------------------


class _GLUBlock(_BaseModule):  # type: ignore[valid-type, misc]
    """Gated Linear Unit block: FC -> BN -> GLU.

    GLU splits the output in half and applies element-wise sigmoid gating
    to one half, multiplying with the other.
    """

    def __init__(self, input_dim: int, output_dim: int) -> None:
        _check_torch()
        super().__init__()
        # Output 2x for GLU split
        self.fc = nn.Linear(input_dim, output_dim * 2)
        self.bn = nn.BatchNorm1d(output_dim * 2)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.bn(self.fc(x))
        h1, h2 = h.chunk(2, dim=-1)
        result: torch.Tensor = h1 * torch.sigmoid(h2)
        return result


# ---------------------------------------------------------------------------
# Attentive Transformer
# ---------------------------------------------------------------------------


class _AttentiveTransformer(_BaseModule):  # type: ignore[valid-type, misc]
    """Computes attention mask using prior scales and sparsemax."""

    def __init__(self, input_dim: int, output_dim: int) -> None:
        _check_torch()
        super().__init__()
        self.fc = nn.Linear(input_dim, output_dim)
        self.bn = nn.BatchNorm1d(output_dim)
        self.sparsemax = _Sparsemax()

    def forward(self, x: torch.Tensor, prior_scales: torch.Tensor) -> torch.Tensor:
        h = self.bn(self.fc(x))
        h = h * prior_scales
        result: torch.Tensor = self.sparsemax(h)
        return result


# ---------------------------------------------------------------------------
# TabNet Encoder
# ---------------------------------------------------------------------------


class _TabNetEncoder(_BaseModule):  # type: ignore[valid-type, misc]
    """TabNet encoder with sequential attention.

    Each step:
    1. AttentiveTransformer produces feature mask from processed features.
    2. Mask selects input features.
    3. Shared FC layers process masked features.
    4. Independent FC layers further process per step.
    5. Output and importance are accumulated.
    """

    def __init__(
        self,
        input_dim: int,
        hidden_dim: int,
        attention_dim: int,
        n_steps: int,
        n_shared: int,
        n_independent: int,
        relaxation_factor: float,
    ) -> None:
        _check_torch()
        super().__init__()
        self.input_dim = input_dim
        self.hidden_dim = hidden_dim
        self.n_steps = n_steps
        self.relaxation_factor = relaxation_factor

        # Initial batch normalization on input
        self.initial_bn = nn.BatchNorm1d(input_dim)

        # Shared layers (used by all steps)
        self.shared_layers = nn.ModuleList()
        for i in range(n_shared):
            in_d = input_dim if i == 0 else hidden_dim
            self.shared_layers.append(_GLUBlock(in_d, hidden_dim))

        # Per-step independent layers
        self.step_independent = nn.ModuleList()
        for _ in range(n_steps):
            layers = nn.ModuleList()
            for _ in range(n_independent):
                layers.append(_GLUBlock(hidden_dim, hidden_dim))
            self.step_independent.append(layers)

        # Per-step attention transformers
        self.attention_transformers = nn.ModuleList()
        for _ in range(n_steps):
            self.attention_transformers.append(_AttentiveTransformer(hidden_dim, input_dim))

        # Feature processing for attention input
        self.step_feat_transforms = nn.ModuleList()
        for _ in range(n_steps):
            self.step_feat_transforms.append(
                nn.Sequential(nn.Linear(input_dim, hidden_dim), nn.BatchNorm1d(hidden_dim))
            )

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, list[torch.Tensor]]:
        """Forward pass.

        Returns:
            (output, importance, masks)
            output: aggregated step outputs (batch, hidden_dim)
            importance: accumulated attention masks (batch, input_dim)
            masks: list of per-step attention masks
        """
        batch_size = x.size(0)
        x_bn = self.initial_bn(x)

        # Prior scales start as ones (all features equally available)
        prior_scales = torch.ones(batch_size, self.input_dim, device=x.device)
        output_aggregate = torch.zeros(batch_size, self.hidden_dim, device=x.device)
        importance = torch.zeros(batch_size, self.input_dim, device=x.device)
        masks: list[torch.Tensor] = []

        for step in range(self.n_steps):
            # Process features for attention computation
            h_for_attn = self.step_feat_transforms[step](x_bn)

            # Compute attention mask
            mask = self.attention_transformers[step](h_for_attn, prior_scales)
            masks.append(mask)

            # Update prior scales (reduce weight of previously selected features)
            prior_scales = prior_scales * (self.relaxation_factor - mask)

            # Apply mask to input
            masked_x = mask * x_bn

            # Pass through shared layers
            h = masked_x
            for shared_layer in self.shared_layers:
                h = shared_layer(h)

            # Pass through step-independent layers
            for ind_layer in self.step_independent[step]:  # type: ignore[attr-defined]
                h = ind_layer(h)

            # Aggregate outputs
            output_aggregate = output_aggregate + nn.functional.relu(h)

            # Accumulate feature importance
            importance = importance + mask

        return output_aggregate, importance, masks


# ---------------------------------------------------------------------------
# TabNet Model (public API)
# ---------------------------------------------------------------------------


class TabNetModel:
    """TabNet prediction model with interpretable attention.

    Parameters:
        config: Optional TabNetConfig for hyperparameters.
    """

    def __init__(self, config: TabNetConfig | None = None) -> None:
        self.config = config or TabNetConfig()
        self._encoder: _TabNetEncoder | None = None
        self._head: nn.Linear | None = None  # type: ignore[assignment]
        self._fitted = False
        self._input_dim: int | None = None

    def fit(self, X: np.ndarray, y: np.ndarray) -> dict[str, list[float]]:
        """Train the TabNet model.

        Args:
            X: Feature array of shape (n_samples, n_features).
            y: Binary labels (0/1) of shape (n_samples,).

        Returns:
            Dictionary with 'loss' key containing per-epoch loss values.
        """
        _check_torch()
        cfg = self.config
        n_samples, n_features = X.shape
        self._input_dim = n_features

        # Build encoder and classification head
        self._encoder = _TabNetEncoder(
            input_dim=n_features,
            hidden_dim=cfg.hidden_dim,
            attention_dim=cfg.attention_dim,
            n_steps=cfg.n_steps,
            n_shared=cfg.n_shared,
            n_independent=cfg.n_independent,
            relaxation_factor=cfg.relaxation_factor,
        )
        self._head = nn.Linear(cfg.hidden_dim, 1)

        X_t = torch.tensor(X, dtype=torch.float32)
        y_t = torch.tensor(y, dtype=torch.float32).unsqueeze(-1)

        params = list(self._encoder.parameters()) + list(self._head.parameters())
        optimizer = torch.optim.Adam(params, lr=cfg.learning_rate)
        loss_fn = nn.BCEWithLogitsLoss()

        history: list[float] = []
        n_batches = max(1, n_samples // cfg.batch_size)

        self._encoder.train()
        self._head.train()

        for epoch in range(cfg.n_epochs):
            # Shuffle data each epoch
            perm = torch.randperm(n_samples)
            X_shuf = X_t[perm]
            y_shuf = y_t[perm]

            epoch_loss = 0.0
            for batch_idx in range(n_batches):
                start = batch_idx * cfg.batch_size
                end = min(start + cfg.batch_size, n_samples)
                xb = X_shuf[start:end]
                yb = y_shuf[start:end]

                optimizer.zero_grad()
                output, _importance, masks = self._encoder(xb)
                logits = self._head(output)
                bce_loss = loss_fn(logits, yb)

                # Sparsity regularization: entropy of attention masks
                sparsity_loss = torch.tensor(0.0)
                for mask in masks:
                    # Entropy of mask distribution per sample
                    sparsity_loss = sparsity_loss + torch.mean(
                        torch.sum(-mask * torch.log(mask + 1e-15), dim=-1)
                    )
                sparsity_loss = cfg.sparsity_coefficient * sparsity_loss / max(len(masks), 1)

                loss = bce_loss + sparsity_loss
                loss.backward()
                optimizer.step()
                epoch_loss += loss.item() * (end - start)

            epoch_loss /= n_samples
            history.append(epoch_loss)

        self._fitted = True
        logger.info(
            "TabNetModel fitted: %d samples, %d features, final loss=%.4f",
            n_samples,
            n_features,
            history[-1] if history else float("nan"),
        )
        return {"loss": history}

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Predict probabilities for binary classification.

        Args:
            X: Feature array of shape (n_samples, n_features).

        Returns:
            Probability array of shape (n_samples,) in [0, 1].
        """
        _check_torch()
        if not self._fitted or self._encoder is None or self._head is None:
            raise RuntimeError("Must call fit() before predict_proba()")

        self._encoder.eval()
        self._head.eval()

        X_t = torch.tensor(X, dtype=torch.float32)
        with torch.no_grad():
            output, _, _ = self._encoder(X_t)
            logits = self._head(output)
            probs = torch.sigmoid(logits).squeeze(-1)
        return np.asarray(probs.numpy())

    def feature_importance(self, X: np.ndarray) -> np.ndarray:
        """Compute per-sample feature importance from attention masks.

        Args:
            X: Feature array of shape (n_samples, n_features).

        Returns:
            Importance array of shape (n_samples, n_features), non-negative.
            Each row sums to approximately n_steps (accumulated mask weights).
        """
        _check_torch()
        if not self._fitted or self._encoder is None:
            raise RuntimeError("Must call fit() before feature_importance()")

        self._encoder.eval()

        X_t = torch.tensor(X, dtype=torch.float32)
        with torch.no_grad():
            _, importance, _ = self._encoder(X_t)
        return np.asarray(importance.numpy())

    def save(self, path: str | Path) -> None:
        """Save model to directory (config.json + tabnet.pt).

        Args:
            path: Directory to save model artifacts.
        """
        _check_torch()
        if not self._fitted or self._encoder is None or self._head is None:
            raise RuntimeError("Cannot save unfitted TabNetModel")

        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        config_data = asdict(self.config)
        config_data["input_dim"] = self._input_dim

        state_dict = {
            "encoder": self._encoder.state_dict(),
            "head": self._head.state_dict(),
        }
        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            state_dict, save_dir / "tabnet.pt", config_data, save_dir / "config.json"
        )
        logger.info("TabNetModel saved to %s", save_dir)

    @classmethod
    def load(cls, path: str | Path) -> TabNetModel:
        """Load model from directory.

        Args:
            path: Directory containing config.json and tabnet.pt.

        Returns:
            Loaded TabNetModel instance.
        """
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "tabnet.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"tabnet checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and tabnet.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.
        meta.pop("weights_sha256", None)

        input_dim = meta.pop("input_dim")
        config = TabNetConfig(**meta)
        model = cls(config=config)
        model._input_dim = input_dim

        model._encoder = _TabNetEncoder(
            input_dim=input_dim,
            hidden_dim=config.hidden_dim,
            attention_dim=config.attention_dim,
            n_steps=config.n_steps,
            n_shared=config.n_shared,
            n_independent=config.n_independent,
            relaxation_factor=config.relaxation_factor,
        )
        model._head = nn.Linear(config.hidden_dim, 1)

        state = torch.load(weights_path, weights_only=True)
        model._encoder.load_state_dict(state["encoder"])
        model._head.load_state_dict(state["head"])
        model._fitted = True

        return model
