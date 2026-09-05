"""Deep learning factor alpha via autoencoder for equities.

Learns latent factors from the cross-section of stock returns, then
generates alpha signals from reconstruction residuals.  Stocks with
large positive residuals are "underpriced" — the model says they
should have had lower returns than observed, implying unexplained
alpha.

Architecture:
    Input: (n_stocks, n_features) cross-sectional returns/features
    Encoder: Linear stack → n_factors latent bottleneck
    Decoder: Linear stack → reconstruct input
    Alpha: residual = actual - reconstructed

References:
    Gu, Kelly & Xiu (2021) "Autoencoder Asset Pricing Models" (JoE)
    Chen, Pelger & Zhu (2024) "Deep Learning in Asset Pricing"

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from sibyl.atomic_io import (
    CheckpointIntegrityError,
    atomic_checkpoint_save,
    atomic_write_bytes,
    sha256_file,
)

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    """Guard for optional torch dependency."""
    if torch is None:
        raise ImportError(
            "DLFactorAlphaModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


@dataclass(frozen=True)
class DLFactorConfig:
    """Configuration for the factor autoencoder.

    Parameters
    ----------
    n_factors : int
        Number of latent factors (bottleneck dimension).
    hidden_dims : tuple[int, ...]
        Hidden layer sizes for encoder (decoder mirrors in reverse).
    dropout : float
        Dropout rate between hidden layers.
    learning_rate : float
        Adam learning rate.
    n_epochs : int
        Maximum training epochs.
    batch_size : int
        Mini-batch size for training.
    """

    n_factors: int = 10
    hidden_dims: tuple[int, ...] = (128, 64)
    dropout: float = 0.1
    learning_rate: float = 1e-3
    n_epochs: int = 100
    batch_size: int = 256


class _FactorAutoencoder(_BaseModule):  # type: ignore[valid-type, misc]
    """Symmetric encoder-decoder for cross-sectional factor extraction.

    The encoder compresses input features into ``n_factors`` latent
    dimensions.  The decoder reconstructs the original input.  The
    bottleneck representation corresponds to latent risk factors, and
    reconstruction error isolates stock-specific (idiosyncratic) alpha.

    Parameters
    ----------
    input_dim : int
        Number of input features per stock.
    n_factors : int
        Bottleneck dimension (number of latent factors).
    hidden_dims : tuple[int, ...]
        Hidden layer sizes for the encoder path.
    dropout : float
        Dropout probability between hidden layers.
    """

    def __init__(
        self,
        input_dim: int,
        n_factors: int,
        hidden_dims: tuple[int, ...],
        dropout: float,
    ) -> None:
        super().__init__()
        self.input_dim = input_dim
        self.n_factors = n_factors

        # --- Encoder ---
        encoder_layers: list[nn.Module] = []
        prev_dim = input_dim
        for h_dim in hidden_dims:
            encoder_layers.extend(
                [
                    nn.Linear(prev_dim, h_dim),
                    nn.BatchNorm1d(h_dim),
                    nn.ReLU(),
                    nn.Dropout(dropout),
                ]
            )
            prev_dim = h_dim
        # Final encoder projection to bottleneck (no dropout/activation)
        encoder_layers.append(nn.Linear(prev_dim, n_factors))
        self.encoder = nn.Sequential(*encoder_layers)

        # --- Decoder (mirror of encoder) ---
        decoder_layers: list[nn.Module] = []
        prev_dim = n_factors
        for h_dim in reversed(hidden_dims):
            decoder_layers.extend(
                [
                    nn.Linear(prev_dim, h_dim),
                    nn.BatchNorm1d(h_dim),
                    nn.ReLU(),
                    nn.Dropout(dropout),
                ]
            )
            prev_dim = h_dim
        # Final decoder projection back to input space
        decoder_layers.append(nn.Linear(prev_dim, input_dim))
        self.decoder = nn.Sequential(*decoder_layers)

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Encode then decode.

        Parameters
        ----------
        x : torch.Tensor
            Input of shape ``(batch, input_dim)``.

        Returns
        -------
        tuple[torch.Tensor, torch.Tensor]
            ``(reconstruction, factors)`` where reconstruction has the same
            shape as *x* and factors has shape ``(batch, n_factors)``.
        """
        factors = self.encoder(x)
        reconstruction = self.decoder(factors)
        return reconstruction, factors


class DLFactorAlphaModel:
    """Autoencoder-based latent factor model for equities alpha.

    Compresses the cross-section of stock returns/features into
    ``n_factors`` latent factors via a symmetric autoencoder.  The
    alpha signal is the reconstruction residual: stocks whose
    observed returns significantly exceed the model's reconstruction
    carry unexplained positive alpha.

    Parameters
    ----------
    config : DLFactorConfig | None
        Model configuration.  Defaults are used when *None*.
    """

    def __init__(self, config: DLFactorConfig | None = None) -> None:
        _check_torch()
        self.config = config or DLFactorConfig()
        self._net: _FactorAutoencoder | None = None
        self._fitted = False
        self._input_dim: int | None = None
        self._train_mean: np.ndarray | None = None
        self._train_std: np.ndarray | None = None

    # -------------------------------------------------------------- #
    #  Properties                                                      #
    # -------------------------------------------------------------- #

    @property
    def is_fitted(self) -> bool:
        """Whether the model has been trained."""
        return self._fitted

    # -------------------------------------------------------------- #
    #  Training                                                        #
    # -------------------------------------------------------------- #

    def fit(self, returns: np.ndarray) -> None:
        """Train the autoencoder on a cross-section of returns/features.

        Parameters
        ----------
        returns : np.ndarray
            Array of shape ``(n_samples, n_features)``.  Each row is one
            stock-period observation.
        """
        _check_torch()
        from sibyl.learning.device import get_device

        if returns.ndim != 2:
            raise ValueError(f"Expected 2-D array, got {returns.ndim}-D")

        n_samples, n_features = returns.shape
        self._input_dim = n_features

        # Standardize
        self._train_mean = np.nanmean(returns, axis=0).astype(np.float32)
        self._train_std = np.nanstd(returns, axis=0).astype(np.float32)
        self._train_std[self._train_std < 1e-8] = 1.0  # avoid div-by-zero

        X = (returns - self._train_mean) / self._train_std
        X = np.nan_to_num(X, nan=0.0).astype(np.float32)

        device = get_device()
        self._net = _FactorAutoencoder(
            input_dim=n_features,
            n_factors=self.config.n_factors,
            hidden_dims=self.config.hidden_dims,
            dropout=self.config.dropout,
        )
        self._net.to(device)

        optimizer = torch.optim.Adam(self._net.parameters(), lr=self.config.learning_rate)

        X_tensor = torch.from_numpy(X).to(device)
        dataset = torch.utils.data.TensorDataset(X_tensor)
        batch_size = min(self.config.batch_size, n_samples)
        loader = torch.utils.data.DataLoader(dataset, batch_size=batch_size, shuffle=True)

        self._net.train()
        for epoch in range(self.config.n_epochs):
            epoch_loss = 0.0
            n_batches = 0
            for (batch,) in loader:
                optimizer.zero_grad()
                reconstruction, _factors = self._net(batch)
                loss = torch.nn.functional.mse_loss(reconstruction, batch)
                loss.backward()
                optimizer.step()
                epoch_loss += loss.item()
                n_batches += 1

            if (epoch + 1) % 20 == 0:
                avg_loss = epoch_loss / max(n_batches, 1)
                logger.debug(
                    "DLFactorAlpha epoch %d/%d  loss=%.6f",
                    epoch + 1,
                    self.config.n_epochs,
                    avg_loss,
                )

        # Move to CPU for inference (avoids device mismatch with numpy inputs)
        self._net.cpu()
        self._net.eval()
        self._fitted = True

    # -------------------------------------------------------------- #
    #  Inference                                                       #
    # -------------------------------------------------------------- #

    def _prepare_input(self, returns: np.ndarray) -> torch.Tensor:
        """Standardize and convert to tensor."""
        if not self._fitted or self._net is None:
            raise RuntimeError("Model not fitted. Call fit() first.")
        if self._train_mean is None or self._train_std is None:
            raise RuntimeError("Training statistics missing.")

        if returns.ndim == 1:
            returns = returns.reshape(1, -1)

        X = (returns - self._train_mean) / self._train_std
        X = np.nan_to_num(X, nan=0.0).astype(np.float32)
        return torch.from_numpy(X)

    def extract_factors(self, returns: np.ndarray) -> np.ndarray:
        """Extract latent factors from the bottleneck layer.

        Parameters
        ----------
        returns : np.ndarray
            Array of shape ``(n_samples, n_features)``.

        Returns
        -------
        np.ndarray
            Latent factors of shape ``(n_samples, n_factors)``.
        """
        _check_torch()
        x = self._prepare_input(returns)
        assert self._net is not None
        self._net.eval()
        with torch.no_grad():
            _, factors = self._net(x)
        return np.asarray(factors.cpu().numpy())

    def alpha_signal(self, returns: np.ndarray) -> np.ndarray:
        """Compute alpha signal as reconstruction residual.

        ``alpha = actual_standardized - reconstructed``

        Positive values indicate the stock's returns exceed what the
        factor model explains — potential underpricing.

        Parameters
        ----------
        returns : np.ndarray
            Array of shape ``(n_samples, n_features)``.

        Returns
        -------
        np.ndarray
            Per-sample alpha signal of shape ``(n_samples,)``.
        """
        _check_torch()
        x = self._prepare_input(returns)
        assert self._net is not None
        self._net.eval()
        with torch.no_grad():
            reconstruction, _ = self._net(x)
        residual = x - reconstruction
        # Aggregate across features — mean residual per stock
        return np.asarray(residual.mean(dim=1).cpu().numpy())

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Convert alpha signal to probability-like score in [0, 1].

        Uses a sigmoid transformation on the alpha signal so that
        strong positive alpha maps to values near 1.0 and strong
        negative alpha maps to values near 0.0.

        Parameters
        ----------
        X : np.ndarray
            Array of shape ``(n_samples, n_features)``.

        Returns
        -------
        np.ndarray
            Probabilities in [0, 1] of shape ``(n_samples,)``.
        """
        alpha = self.alpha_signal(X)
        # Sigmoid transform: 1 / (1 + exp(-alpha))
        return np.asarray(1.0 / (1.0 + np.exp(-alpha)))

    # -------------------------------------------------------------- #
    #  Persistence                                                     #
    # -------------------------------------------------------------- #

    def save(self, path: str) -> None:
        """Save model to directory.

        Saves network weights, configuration, and training statistics.

        Parameters
        ----------
        path : str
            Directory path for saved artifacts.
        """
        _check_torch()
        if not self._fitted or self._net is None:
            raise RuntimeError("Cannot save unfitted model.")

        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        # stats.npz is a RESIDUAL extra file (brief: multi-file sites don't
        # force into the 2-file helper) — written FIRST, atomic on its own
        # via atomic_write_bytes, and its hash stamped into meta as
        # "stats_sha256" BEFORE the pair commit below. Ordering analysis: a
        # crash after this write but before the config commit leaves a NEW
        # stats.npz beside an OLD config still carrying the OLD stats hash —
        # loud mismatch at load (below). A crash between the config commit
        # and the factor_ae.pt rename is caught by the PRIMARY (factor_ae)
        # hash check. So every crash state is loud-or-consistent; only a
        # legacy config (no stats_sha256 key) takes the documented one-shot
        # legacy branch, same accepted class as #2101's transition.
        assert self._train_mean is not None
        assert self._train_std is not None
        buf = io.BytesIO()
        np.savez(buf, mean=self._train_mean, std=self._train_std)
        stats_bytes = buf.getvalue()
        stats_sha256 = hashlib.sha256(stats_bytes).hexdigest()
        atomic_write_bytes(save_dir / "stats.npz", stats_bytes)

        meta = {
            "input_dim": self._input_dim,
            "n_factors": self.config.n_factors,
            "hidden_dims": list(self.config.hidden_dims),
            "dropout": self.config.dropout,
            "learning_rate": self.config.learning_rate,
            "n_epochs": self.config.n_epochs,
            "batch_size": self.config.batch_size,
            "fitted": self._fitted,
            "stats_sha256": stats_sha256,
        }

        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._net.state_dict(), save_dir / "factor_ae.pt", meta, save_dir / "config.json"
        )

    @classmethod
    def load(cls, path: str) -> DLFactorAlphaModel:
        """Load model from directory.

        Parameters
        ----------
        path : str
            Directory path containing saved artifacts.

        Returns
        -------
        DLFactorAlphaModel
            Restored model ready for inference.
        """
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "factor_ae.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"dl_factor_alpha checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and factor_ae.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        stats_path = load_dir / "stats.npz"
        expected_stats_sha256 = meta.get("stats_sha256")
        if expected_stats_sha256 is not None:
            actual_stats_sha256 = sha256_file(stats_path)
            if actual_stats_sha256 != expected_stats_sha256:
                raise CheckpointIntegrityError(
                    f"dl_factor_alpha checkpoint at {load_dir}: stats_sha256 mismatch "
                    f"(config expects {expected_stats_sha256}, weights file hashes to "
                    f"{actual_stats_sha256}) — config.json and stats.npz come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before stats_sha256 existed — load as before.

        config = DLFactorConfig(
            n_factors=meta["n_factors"],
            hidden_dims=tuple(meta["hidden_dims"]),
            dropout=meta["dropout"],
            learning_rate=meta["learning_rate"],
            n_epochs=meta["n_epochs"],
            batch_size=meta["batch_size"],
        )
        model = cls(config=config)
        model._input_dim = meta["input_dim"]

        model._net = _FactorAutoencoder(
            input_dim=meta["input_dim"],
            n_factors=config.n_factors,
            hidden_dims=config.hidden_dims,
            dropout=config.dropout,
        )
        model._net.load_state_dict(torch.load(weights_path, weights_only=True, map_location="cpu"))
        model._net.eval()
        model._fitted = meta.get("fitted", True)

        stats = np.load(stats_path)
        model._train_mean = stats["mean"]
        model._train_std = stats["std"]

        return model
