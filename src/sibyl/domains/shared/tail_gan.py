"""Tail-GAN: Generate synthetic tail-risk training samples.

Uses a small Wasserstein GAN with gradient penalty (WGAN-GP) to learn the
distribution of extreme-return feature vectors, then generates synthetic
samples for training augmentation.  This addresses the scarcity of tail events
in historical crypto data (< 5% of samples).

Architecture:
    Generator: noise_dim → hidden → hidden → feature_dim
    Discriminator: feature_dim → hidden → hidden → 1
    Loss: Wasserstein with gradient penalty (WGAN-GP)
    Training: fit on bottom/top quantile rows only

Reference:
    Gulrajani et al. (2017). "Improved Training of Wasserstein GANs."
    arXiv:1704.00028.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from sibyl.atomic_io import (
    CheckpointIntegrityError,
    atomic_checkpoint_save,
    atomic_torch_save,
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
        raise ImportError("TailGAN requires PyTorch. Install with: pip install 'sibyl[deep]'")


class TailGAN:
    """Generate synthetic tail-risk training samples via WGAN-GP.

    Fits a small GAN on the extreme-quantile subset of training data
    (bottom/top by a target-correlated metric), then generates synthetic
    (X, y) pairs matching that tail distribution.

    Example::

        gan = TailGAN(noise_dim=16, hidden_dim=64, n_epochs=200)
        gan.fit(X_train, y_train, tail_quantile=0.05)
        X_syn, y_syn = gan.generate(n_samples=500)
        X_augmented = np.vstack([X_train, X_syn])
        y_augmented = np.concatenate([y_train, y_syn])
    """

    def __init__(
        self,
        noise_dim: int = 16,
        hidden_dim: int = 64,
        n_epochs: int = 200,
        batch_size: int = 64,
        lr: float = 1e-4,
        gp_weight: float = 10.0,
        n_critic: int = 5,
        random_state: int = 42,
    ) -> None:
        _check_torch()
        self.noise_dim = noise_dim
        self.hidden_dim = hidden_dim
        self.n_epochs = n_epochs
        self.batch_size = batch_size
        self.lr = lr
        self.gp_weight = gp_weight
        self.n_critic = n_critic
        self.random_state = random_state

        self._generator: nn.Module | None = None
        self._discriminator: nn.Module | None = None
        self._feature_dim: int | None = None
        self._tail_label_dist: np.ndarray | None = None  # label distribution in tail

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        tail_quantile: float = 0.05,
    ) -> TailGAN:
        """Fit on the tail subset of training data.

        Selects the bottom ``tail_quantile`` and top ``tail_quantile`` of rows
        by the first feature (ret_1d proxy) and trains WGAN-GP on those rows.

        Args:
            X: Training features, shape (n_samples, n_features).
            y: Training labels, shape (n_samples,).
            tail_quantile: Fraction of data to consider as tail (each side).

        Returns:
            self for chaining.
        """
        _check_torch()

        # Select tail rows — use first feature (typically ret_1d) as proxy
        proxy = X[:, 0]
        lower_threshold = np.percentile(proxy, tail_quantile * 100)
        upper_threshold = np.percentile(proxy, (1 - tail_quantile) * 100)
        tail_mask = (proxy <= lower_threshold) | (proxy >= upper_threshold)

        X_tail = X[tail_mask]
        y_tail = y[tail_mask]

        if len(X_tail) < 10:
            logger.warning(
                "Only %d tail samples (need >= 10). Skipping TailGAN fit.",
                len(X_tail),
            )
            return self

        self._feature_dim = X_tail.shape[1]
        self._tail_label_dist = y_tail.astype(float)

        # Build networks
        self._generator = self._build_generator()
        self._discriminator = self._build_discriminator()

        # Prepare data tensor — concatenate features + label as last column
        data = np.hstack([X_tail, y_tail.reshape(-1, 1)]).astype(np.float32)
        data_tensor = torch.from_numpy(data)

        # Replace NaN with 0 for training stability.
        # NOTE: This biases the GAN toward generating samples with
        # features near 0 where the original data had missing values.
        # For tail-focused generation (which is the use case), missing
        # features are typically non-informative and zeroing them is
        # a reasonable default.  If NaN patterns are correlated with
        # tail events, consider imputing with column medians instead.
        data_tensor = torch.nan_to_num(data_tensor, nan=0.0)

        # Optimizers
        opt_g = torch.optim.Adam(self._generator.parameters(), lr=self.lr, betas=(0.0, 0.9))
        opt_d = torch.optim.Adam(
            self._discriminator.parameters(),
            lr=self.lr,
            betas=(0.0, 0.9),
        )

        torch.manual_seed(self.random_state)
        n_tail = len(data_tensor)

        for epoch in range(self.n_epochs):
            # Shuffle
            perm = torch.randperm(n_tail)
            data_tensor = data_tensor[perm]

            for batch_start in range(0, n_tail, self.batch_size):
                real = data_tensor[batch_start : batch_start + self.batch_size]
                batch_n = real.shape[0]
                if batch_n < 2:
                    continue

                # --- Train discriminator ---
                for _ in range(self.n_critic):
                    noise = torch.randn(batch_n, self.noise_dim)
                    fake = self._generator(noise)

                    d_real = self._discriminator(real).mean()
                    d_fake = self._discriminator(fake.detach()).mean()
                    gp = self._gradient_penalty(real, fake.detach())
                    d_loss = d_fake - d_real + self.gp_weight * gp

                    opt_d.zero_grad()
                    d_loss.backward()
                    opt_d.step()

                # --- Train generator ---
                noise = torch.randn(batch_n, self.noise_dim)
                fake = self._generator(noise)
                g_loss = -self._discriminator(fake).mean()

                opt_g.zero_grad()
                g_loss.backward()
                opt_g.step()

        logger.info(
            "TailGAN fit complete: %d tail samples, %d epochs, dim=%d",
            n_tail,
            self.n_epochs,
            self._feature_dim,
        )
        return self

    def generate(self, n_samples: int) -> tuple[np.ndarray, np.ndarray]:
        """Generate synthetic (X, y) samples matching the tail distribution.

        Args:
            n_samples: Number of synthetic samples to generate.

        Returns:
            Tuple of (X_synthetic, y_synthetic).

        Raises:
            RuntimeError: If fit() has not been called.
        """
        _check_torch()

        if self._generator is None or self._feature_dim is None:
            raise RuntimeError("TailGAN has not been fit. Call fit() first.")

        self._generator.eval()
        with torch.no_grad():
            noise = torch.randn(n_samples, self.noise_dim)
            generated = self._generator(noise).numpy()

        # Last column is the label (sigmoid → binary)
        X_syn = generated[:, :-1]
        y_raw = generated[:, -1]
        y_syn = (y_raw > 0.5).astype(int)

        return X_syn, y_syn

    def save(self, path: str) -> None:
        """Save fitted GAN state to directory."""
        _check_torch()

        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        meta: dict[str, Any] = {
            "noise_dim": self.noise_dim,
            "hidden_dim": self.hidden_dim,
            "feature_dim": self._feature_dim,
            "n_epochs": self.n_epochs,
            "batch_size": self.batch_size,
        }

        if self._generator is not None and self._discriminator is not None:
            # discriminator.pt is a RESIDUAL extra file (brief: multi-file
            # sites don't force into the 2-file helper) — written FIRST,
            # atomic on its own via atomic_torch_save, whose returned hash we
            # stamp into meta as "discriminator_sha256" BEFORE the pair
            # commit below. Ordering analysis: a crash after this rename but
            # before the config commit leaves a NEW discriminator.pt beside
            # an OLD config still carrying the OLD discriminator hash — loud
            # mismatch at load (below). A crash between the config commit
            # and the generator rename is caught by the PRIMARY (generator)
            # hash check. So every crash state is loud-or-consistent; only a
            # legacy config (no discriminator_sha256 key) takes the
            # documented one-shot legacy branch, same accepted class as
            # #2101's transition.
            discriminator_sha256 = atomic_torch_save(
                self._discriminator.state_dict(), save_dir / "discriminator.pt"
            )
            meta["discriminator_sha256"] = discriminator_sha256

            # Config committed FIRST (carrying the staged weights' hash),
            # weights renamed LAST: every crash state is consistent or fails
            # loud at load.
            atomic_checkpoint_save(
                self._generator.state_dict(),
                save_dir / "generator.pt",
                meta,
                save_dir / "tail_gan_meta.json",
            )
        elif self._generator is not None:
            atomic_checkpoint_save(
                self._generator.state_dict(),
                save_dir / "generator.pt",
                meta,
                save_dir / "tail_gan_meta.json",
            )
        elif self._discriminator is not None:
            atomic_checkpoint_save(
                self._discriminator.state_dict(),
                save_dir / "discriminator.pt",
                meta,
                save_dir / "tail_gan_meta.json",
            )
        else:
            atomic_write_text(save_dir / "tail_gan_meta.json", json.dumps(meta))

    @classmethod
    def load(cls, path: str) -> TailGAN:
        """Load a fitted TailGAN from directory."""
        _check_torch()

        load_dir = Path(path)
        meta = json.loads((load_dir / "tail_gan_meta.json").read_text())
        generator_weights_path = load_dir / "generator.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None and generator_weights_path.exists():
            actual_sha256 = sha256_file(generator_weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"tail_gan checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — tail_gan_meta.json and generator.pt come "
                    "from different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed, or the
        # generator was saved as the sole weights file under a different
        # name — load as before.

        discriminator_weights_path = load_dir / "discriminator.pt"
        expected_discriminator_sha256 = meta.get("discriminator_sha256")
        if expected_discriminator_sha256 is not None and discriminator_weights_path.exists():
            actual_discriminator_sha256 = sha256_file(discriminator_weights_path)
            if actual_discriminator_sha256 != expected_discriminator_sha256:
                raise CheckpointIntegrityError(
                    f"tail_gan checkpoint at {load_dir}: discriminator_sha256 mismatch "
                    f"(config expects {expected_discriminator_sha256}, weights file "
                    f"hashes to {actual_discriminator_sha256}) — tail_gan_meta.json and "
                    "discriminator.pt come from different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before discriminator_sha256 existed, or
        # the discriminator was saved as the sole weights file under a
        # different name — load as before.

        gan = cls(
            noise_dim=meta["noise_dim"],
            hidden_dim=meta["hidden_dim"],
            n_epochs=meta["n_epochs"],
            batch_size=meta.get("batch_size", 64),
        )
        gan._feature_dim = meta["feature_dim"]

        gan._generator = gan._build_generator()
        gan._generator.load_state_dict(torch.load(generator_weights_path, weights_only=True))

        gan._discriminator = gan._build_discriminator()
        gan._discriminator.load_state_dict(
            torch.load(load_dir / "discriminator.pt", weights_only=True),
        )

        return gan

    # --- Internal helpers ---

    def _build_generator(self) -> nn.Module:
        """3-layer MLP: noise_dim → hidden → hidden → (feature_dim + 1)."""
        assert self._feature_dim is not None
        data_dim = self._feature_dim + 1  # features + label
        return nn.Sequential(
            nn.Linear(self.noise_dim, self.hidden_dim),
            nn.ReLU(),
            nn.Linear(self.hidden_dim, self.hidden_dim),
            nn.ReLU(),
            nn.Linear(self.hidden_dim, data_dim),
        )

    def _build_discriminator(self) -> nn.Module:
        """3-layer MLP: (feature_dim + 1) → hidden → hidden → 1."""
        assert self._feature_dim is not None
        data_dim = self._feature_dim + 1
        return nn.Sequential(
            nn.Linear(data_dim, self.hidden_dim),
            nn.LeakyReLU(0.2),
            nn.Linear(self.hidden_dim, self.hidden_dim),
            nn.LeakyReLU(0.2),
            nn.Linear(self.hidden_dim, 1),
        )

    def _gradient_penalty(
        self,
        real: torch.Tensor,
        fake: torch.Tensor,
    ) -> torch.Tensor:
        """Compute gradient penalty for WGAN-GP."""
        assert self._discriminator is not None
        batch_size = real.shape[0]
        alpha = torch.rand(batch_size, 1)
        interpolated = (alpha * real + (1 - alpha) * fake).requires_grad_(True)

        d_interpolated = self._discriminator(interpolated)
        gradients = torch.autograd.grad(
            outputs=d_interpolated,
            inputs=interpolated,
            grad_outputs=torch.ones_like(d_interpolated),
            create_graph=True,
            retain_graph=True,
        )[0]

        gradient_norm = gradients.view(batch_size, -1).norm(2, dim=1)
        penalty: torch.Tensor = ((gradient_norm - 1) ** 2).mean()
        return penalty
