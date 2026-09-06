"""VAE-based synthetic data augmentation for tail-risk samples.

Uses a Variational Autoencoder (beta-VAE) to learn the latent distribution of
extreme-return feature vectors, then generates synthetic samples for training
augmentation.  This addresses the scarcity of tail events in historical data
(< 5% of samples) with a smoother latent space than GAN-based alternatives.

Architecture:
    Encoder: feature_dim -> hidden -> hidden -> (mu, logvar) each latent_dim
    Decoder: latent_dim -> hidden -> hidden -> feature_dim
    Loss: MSE reconstruction + beta * KL divergence
    Training: fit on bottom/top quantile rows only

Reference:
    Kingma & Welling (2014). "Auto-Encoding Variational Bayes."
    arXiv:1312.6114.
    Higgins et al. (2017). "beta-VAE: Learning Basic Visual Concepts with a
    Constrained Variational Framework." ICLR 2017.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from sibyl.atomic_io import (
    CheckpointIntegrityError,
    atomic_checkpoint_save,
    atomic_write_text,
    sha256_file,
)

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]


def _check_torch() -> None:
    """Raise ImportError if torch is not available."""
    if torch is None:
        raise ImportError("VAEAugmentor requires PyTorch. Install with: pip install 'sibyl[deep]'")


# Allow _VAENetwork to inherit from nn.Module when torch is available,
# or from object when it is not (so the class body can still be parsed).
_BaseModule = nn.Module if nn is not None else object


@dataclass
class VAEConfig:
    """Configuration for VAE-based synthetic augmentation."""

    latent_dim: int = 8
    hidden_dim: int = 64
    n_epochs: int = 200
    lr: float = 1e-3
    beta: float = 1.0  # KL weight (beta-VAE)
    tail_quantile: float = 0.05


class _VAENetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Variational Autoencoder network.

    Encoder maps features to (mu, logvar) in latent space;
    decoder reconstructs features from latent samples.
    """

    def __init__(self, feature_dim: int, latent_dim: int, hidden_dim: int) -> None:
        super().__init__()
        # Encoder
        self.enc = nn.Sequential(
            nn.Linear(feature_dim, hidden_dim),
            nn.ReLU(),
            nn.Linear(hidden_dim, hidden_dim),
            nn.ReLU(),
        )
        self.fc_mu = nn.Linear(hidden_dim, latent_dim)
        self.fc_logvar = nn.Linear(hidden_dim, latent_dim)

        # Decoder
        self.dec = nn.Sequential(
            nn.Linear(latent_dim, hidden_dim),
            nn.ReLU(),
            nn.Linear(hidden_dim, hidden_dim),
            nn.ReLU(),
            nn.Linear(hidden_dim, feature_dim),
        )

    def encode(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Encode input to latent (mu, logvar)."""
        h = self.enc(x)
        return self.fc_mu(h), self.fc_logvar(h)

    def reparameterize(
        self,
        mu: torch.Tensor,
        logvar: torch.Tensor,
    ) -> torch.Tensor:
        """Reparameterization trick: mu + eps * exp(0.5 * logvar)."""
        std = torch.exp(0.5 * logvar)
        eps = torch.randn_like(std)
        return mu + eps * std

    def decode(self, z: torch.Tensor) -> torch.Tensor:
        """Decode latent vector to reconstructed features."""
        return self.dec(z)  # type: ignore[no-any-return]

    def forward(
        self,
        x: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Forward pass returning (reconstructed, mu, logvar)."""
        mu, logvar = self.encode(x)
        z = self.reparameterize(mu, logvar)
        return self.decode(z), mu, logvar


class VAEAugmentor:
    """Generate synthetic tail-risk training samples via beta-VAE.

    Fits a VAE on the extreme-quantile subset of training data
    (bottom/top by the first feature), then generates synthetic
    (X, y) pairs by sampling from the learned latent space.

    Example::

        aug = VAEAugmentor(VAEConfig(latent_dim=8, n_epochs=200))
        aug.fit(X_train, y_train, tail_quantile=0.05)
        X_syn, y_syn = aug.generate(n_samples=500)
        X_augmented = np.vstack([X_train, X_syn])
        y_augmented = np.concatenate([y_train, y_syn])
    """

    def __init__(self, config: VAEConfig | None = None) -> None:
        _check_torch()
        self.config = config or VAEConfig()
        self._vae: _VAENetwork | None = None
        self._feature_dim: int | None = None
        self._tail_labels: np.ndarray | None = None  # label distribution in tail

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        tail_quantile: float | None = None,
    ) -> VAEAugmentor:
        """Fit on the tail subset of training data.

        Selects the bottom ``tail_quantile`` and top ``tail_quantile`` of rows
        by the first feature (ret_1d proxy) and trains the VAE on those rows.

        Args:
            X: Training features, shape (n_samples, n_features).
            y: Training labels, shape (n_samples,).
            tail_quantile: Fraction of data to consider as tail (each side).
                Overrides ``config.tail_quantile`` if provided.

        Returns:
            self for chaining.
        """
        _check_torch()

        q = tail_quantile if tail_quantile is not None else self.config.tail_quantile

        # Select tail rows -- use first feature (typically ret_1d) as proxy
        proxy = X[:, 0]
        lower_threshold = np.percentile(proxy, q * 100)
        upper_threshold = np.percentile(proxy, (1 - q) * 100)
        tail_mask = (proxy <= lower_threshold) | (proxy >= upper_threshold)

        X_tail = X[tail_mask]
        y_tail = y[tail_mask]

        if len(X_tail) < 10:
            logger.warning(
                "Only %d tail samples (need >= 10). Skipping VAE fit.",
                len(X_tail),
            )
            return self

        self._feature_dim = X_tail.shape[1]
        self._tail_labels = y_tail.astype(float)

        # Build network
        self._vae = _VAENetwork(
            self._feature_dim,
            self.config.latent_dim,
            self.config.hidden_dim,
        )

        # Prepare data tensor
        data = X_tail.astype(np.float32)
        data_tensor = torch.from_numpy(data)
        data_tensor = torch.nan_to_num(data_tensor, nan=0.0)

        optimizer = torch.optim.Adam(self._vae.parameters(), lr=self.config.lr)
        torch.manual_seed(42)

        self._vae.train()
        for epoch in range(self.config.n_epochs):
            recon, mu, logvar = self._vae(data_tensor)

            # Reconstruction loss (MSE)
            recon_loss = nn.functional.mse_loss(recon, data_tensor)

            # KL divergence: -0.5 * sum(1 + logvar - mu^2 - exp(logvar))
            kl_loss = -0.5 * torch.sum(1 + logvar - mu.pow(2) - logvar.exp())
            kl_loss = kl_loss / data_tensor.shape[0]  # normalize by batch

            loss = recon_loss + self.config.beta * kl_loss

            optimizer.zero_grad()
            loss.backward()
            optimizer.step()

        logger.info(
            "VAE fit complete: %d tail samples, %d epochs, dim=%d, latent=%d",
            len(X_tail),
            self.config.n_epochs,
            self._feature_dim,
            self.config.latent_dim,
        )
        return self

    def generate(self, n_samples: int = 500) -> tuple[np.ndarray, np.ndarray]:
        """Generate synthetic (X, y) samples from the learned latent space.

        Samples z ~ N(0, I) in latent space, decodes to feature space,
        and assigns labels by sampling from the original tail label distribution.

        Args:
            n_samples: Number of synthetic samples to generate.

        Returns:
            Tuple of (X_synthetic, y_synthetic).

        Raises:
            RuntimeError: If fit() has not been called.
        """
        _check_torch()

        if self._vae is None or self._feature_dim is None:
            raise RuntimeError("VAEAugmentor has not been fit. Call fit() first.")

        self._vae.eval()
        with torch.no_grad():
            z = torch.randn(n_samples, self.config.latent_dim)
            X_syn = self._vae.decode(z).numpy()

        # Assign labels by sampling from the original tail label distribution
        rng = np.random.default_rng()
        y_syn = rng.choice(self._tail_labels, size=n_samples, replace=True).astype(int)  # type: ignore[arg-type]

        return X_syn, y_syn

    def save(self, path: str) -> None:
        """Save fitted VAE state to directory (JSON meta + .pt weights)."""
        _check_torch()

        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        meta = {
            "latent_dim": self.config.latent_dim,
            "hidden_dim": self.config.hidden_dim,
            "feature_dim": self._feature_dim,
            "n_epochs": self.config.n_epochs,
            "lr": self.config.lr,
            "beta": self.config.beta,
            "tail_quantile": self.config.tail_quantile,
            "tail_labels": (self._tail_labels.tolist() if self._tail_labels is not None else None),
        }

        if self._vae is not None:
            # Config committed FIRST (carrying the staged weights' hash),
            # weights renamed LAST: every crash state is consistent or fails
            # loud at load.
            atomic_checkpoint_save(
                self._vae.state_dict(), save_dir / "vae.pt", meta, save_dir / "vae_meta.json"
            )
        else:
            # No VAE fitted yet: no weights to save at all.
            atomic_write_text(save_dir / "vae_meta.json", json.dumps(meta))

    @classmethod
    def load(cls, path: str) -> VAEAugmentor:
        """Load a fitted VAEAugmentor from directory."""
        _check_torch()

        load_dir = Path(path)
        meta = json.loads((load_dir / "vae_meta.json").read_text())
        weights_path = load_dir / "vae.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None and weights_path.exists():
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"vae_augmentor checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — vae_meta.json and vae.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed, or no
        # VAE was fitted (no weights file) — load as before.

        config = VAEConfig(
            latent_dim=meta["latent_dim"],
            hidden_dim=meta["hidden_dim"],
            n_epochs=meta["n_epochs"],
            lr=meta.get("lr", 1e-3),
            beta=meta.get("beta", 1.0),
            tail_quantile=meta.get("tail_quantile", 0.05),
        )
        aug = cls(config=config)
        aug._feature_dim = meta["feature_dim"]

        if meta.get("tail_labels") is not None:
            aug._tail_labels = np.array(meta["tail_labels"])

        aug._vae = _VAENetwork(
            aug._feature_dim,
            config.latent_dim,
            config.hidden_dim,
        )
        aug._vae.load_state_dict(
            torch.load(weights_path, weights_only=True),
        )

        return aug
