"""Discrete tokenizer for financial time series.

Converts continuous time series into discrete token sequences via
quantile binning, k-means clustering, or VQ-VAE (Vector Quantized
Variational Autoencoder).  The resulting integer token IDs can be
consumed by transformer-based forecasting models.

Methods:
    quantile  -- deterministic quantile binning (no training, fast)
    kmeans    -- k-means clustering (pure numpy, no sklearn)
    vqvae     -- VQ-VAE with EMA codebook update (requires torch)

Usage::

    from sibyl.learning.discrete_tokenizer import DiscreteTokenizer, TokenizerConfig

    tok = DiscreteTokenizer(TokenizerConfig(vocab_size=128, method="quantile"))
    tok.fit(price_returns)              # (N,) or (N, D)
    tokens = tok.encode(price_returns)  # integer token IDs
    recon  = tok.decode(tokens)         # reconstructed continuous values

References:
    van den Oord, A. et al. (2017). "Neural Discrete Representation
    Learning." NeurIPS 2017.
"""

from __future__ import annotations

import io
import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import (
    CheckpointIntegrityError,
    atomic_checkpoint_save,
    atomic_write_bytes,
    atomic_write_text,
    sha256_file,
)

logger = logging.getLogger(__name__)


def _atomic_save_npy(path: Path, arr: np.ndarray) -> None:
    """Atomic ``np.save`` — stage to an in-memory buffer, then one atomic write.

    ``np.save`` writes directly to whatever file object it's given, so there
    is no separate temp-file step to make atomic here; buffering in memory
    first and handing the final bytes to :func:`atomic_write_bytes` gets the
    same tmp+fsync+rename guarantee the checkpoint pair above gets. These
    arrays have no paired config to hash-verify against (see the module's
    ``save``/``load`` note), so this is atomicity-only, no integrity check.
    """
    buf = io.BytesIO()
    np.save(buf, arr)
    atomic_write_bytes(path, buf.getvalue())


try:
    import torch
    import torch.nn as nn
    import torch.nn.functional as F  # noqa: N812
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        raise ImportError("VQ-VAE tokenizer requires PyTorch. Install with: pip install torch")


def _get_device() -> Any:
    """Get device, preferring centralized DeviceManager."""
    try:
        from sibyl.learning.device import get_device

        return get_device()
    except ImportError:
        if torch is not None and torch.cuda.is_available():
            return torch.device("cuda")
        return torch.device("cpu") if torch is not None else "cpu"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenizerConfig:
    """Configuration for the discrete tokenizer.

    Attributes:
        vocab_size: Number of discrete tokens (codebook size).
        method: Tokenization method -- ``"quantile"``, ``"kmeans"``, or ``"vqvae"``.
        embedding_dim: Latent dimension for VQ-VAE encoder/decoder.
        commitment_cost: VQ-VAE commitment loss weight (beta).
        n_epochs: Training epochs for VQ-VAE.
        ema_decay: Exponential moving average decay for codebook update.
        kmeans_max_iter: Maximum iterations for k-means.
    """

    vocab_size: int = 256
    method: str = "quantile"
    embedding_dim: int = 32
    commitment_cost: float = 0.25
    n_epochs: int = 50
    ema_decay: float = 0.999
    kmeans_max_iter: int = 100


# ---------------------------------------------------------------------------
# VQ-VAE building blocks (torch-dependent)
# ---------------------------------------------------------------------------


class _VQVAEEncoder(_BaseModule):  # type: ignore[valid-type, misc]
    """Simple MLP encoder mapping input to latent space."""

    def __init__(self, input_dim: int, embedding_dim: int) -> None:
        super().__init__()
        hidden = max(embedding_dim * 2, 64)
        self.net = nn.Sequential(
            nn.Linear(input_dim, hidden),
            nn.ReLU(),
            nn.Linear(hidden, embedding_dim),
        )

    def forward(self, x: Any) -> Any:
        return self.net(x)


class _VQVAEDecoder(_BaseModule):  # type: ignore[valid-type, misc]
    """Simple MLP decoder mapping latent back to input space."""

    def __init__(self, embedding_dim: int, output_dim: int) -> None:
        super().__init__()
        hidden = max(embedding_dim * 2, 64)
        self.net = nn.Sequential(
            nn.Linear(embedding_dim, hidden),
            nn.ReLU(),
            nn.Linear(hidden, output_dim),
        )

    def forward(self, x: Any) -> Any:
        return self.net(x)


class _VectorQuantizer(_BaseModule):  # type: ignore[valid-type, misc]
    """Vector quantization with EMA codebook update.

    Given a continuous latent ``z``, snaps each vector to its nearest
    codebook entry and returns the quantized output, the VQ loss, and
    the codebook indices.
    """

    def __init__(
        self,
        vocab_size: int,
        embedding_dim: int,
        commitment_cost: float = 0.25,
        ema_decay: float = 0.999,
    ) -> None:
        super().__init__()
        self.vocab_size = vocab_size
        self.embedding_dim = embedding_dim
        self.commitment_cost = commitment_cost
        self.ema_decay = ema_decay

        # Codebook embeddings
        self.embedding = nn.Embedding(vocab_size, embedding_dim)
        nn.init.uniform_(self.embedding.weight, -1.0 / vocab_size, 1.0 / vocab_size)

        # EMA tracking
        self.register_buffer("_ema_cluster_size", torch.zeros(vocab_size))
        self.register_buffer("_ema_dw", self.embedding.weight.clone())

    def forward(self, z: Any) -> tuple[Any, Any, Any]:
        """Quantize latent vectors.

        Args:
            z: (N, D) continuous latent vectors.

        Returns:
            (quantized, loss, indices) where quantized has the same shape as z,
            loss is the scalar VQ + commitment loss, and indices are (N,) int64.
        """
        # Distances: ||z - e||^2 = ||z||^2 + ||e||^2 - 2 z . e^T
        flat_z = z.reshape(-1, self.embedding_dim)
        distances = (
            flat_z.pow(2).sum(dim=1, keepdim=True)
            + self.embedding.weight.pow(2).sum(dim=1)
            - 2 * flat_z @ self.embedding.weight.t()
        )

        # Nearest codebook entry
        indices = distances.argmin(dim=1)
        quantized = self.embedding(indices).reshape_as(z)

        # EMA codebook update (training only)
        if self.training:
            encodings = F.one_hot(indices, self.vocab_size).float()
            self._ema_cluster_size.mul_(self.ema_decay).add_(
                encodings.sum(0), alpha=1 - self.ema_decay
            )
            dw = encodings.t() @ flat_z
            self._ema_dw.mul_(self.ema_decay).add_(dw, alpha=1 - self.ema_decay)

            # Laplace smoothing
            n = self._ema_cluster_size.sum()
            cluster_size = (self._ema_cluster_size + 1e-5) / (n + self.vocab_size * 1e-5) * n
            self.embedding.weight.data.copy_(self._ema_dw / cluster_size.unsqueeze(1))

        # VQ loss = ||sg[z] - e||^2 + beta * ||z - sg[e]||^2
        e_latent_loss = F.mse_loss(quantized.detach(), z)
        q_latent_loss = F.mse_loss(quantized, z.detach())
        loss = q_latent_loss + self.commitment_cost * e_latent_loss

        # Straight-through estimator
        quantized = z + (quantized - z).detach()

        return quantized, loss, indices


# ---------------------------------------------------------------------------
# Main tokenizer
# ---------------------------------------------------------------------------


class DiscreteTokenizer:
    """Converts continuous data to discrete token sequences and back.

    Supports three methods:

    * ``quantile`` -- fast, deterministic, no learned parameters
    * ``kmeans``   -- pure-numpy k-means clustering
    * ``vqvae``    -- neural VQ-VAE (requires torch)
    """

    def __init__(self, config: TokenizerConfig | None = None) -> None:
        self._config = config or TokenizerConfig()
        self._fitted = False

        # Quantile state
        self._boundaries: np.ndarray | None = None
        self._bin_centers: np.ndarray | None = None

        # KMeans state
        self._centroids: np.ndarray | None = None

        # VQ-VAE state
        self._encoder: Any = None
        self._decoder: Any = None
        self._quantizer: Any = None
        self._input_dim: int = 0

        # Track vocab utilization from last encode
        self._last_unique_tokens: int = 0

    # ---------------------------------------------------------------
    # Public API
    # ---------------------------------------------------------------

    def fit(self, data: np.ndarray) -> None:
        """Fit the tokenizer on training data.

        Args:
            data: 1-D array ``(N,)`` or 2-D array ``(N, D)`` of continuous values.
        """
        data = np.asarray(data, dtype=np.float64)
        if data.ndim == 1:
            data = data.reshape(-1, 1)

        self._input_dim = data.shape[1]

        method = self._config.method
        if method == "quantile":
            self._fit_quantile(data)
        elif method == "kmeans":
            self._fit_kmeans(data)
        elif method == "vqvae":
            self._fit_vqvae(data)
        else:
            raise ValueError(f"Unknown tokenizer method: {method!r}")

        self._fitted = True
        logger.info(
            "DiscreteTokenizer fitted: method=%s vocab_size=%d input_dim=%d",
            method,
            self._config.vocab_size,
            self._input_dim,
        )

    def encode(self, data: np.ndarray) -> np.ndarray:
        """Encode continuous data to integer token IDs.

        Args:
            data: Same shape convention as ``fit`` -- ``(N,)`` or ``(N, D)``.

        Returns:
            Integer array of token IDs in ``[0, vocab_size)``.
        """
        if not self._fitted:
            raise RuntimeError("Tokenizer not fitted. Call fit() first.")

        data = np.asarray(data, dtype=np.float64)
        was_1d = data.ndim == 1
        if was_1d:
            data = data.reshape(-1, 1)

        method = self._config.method
        if method == "quantile":
            tokens = self._quantile_encode(data)
        elif method == "kmeans":
            tokens = self._kmeans_encode(data)
        elif method == "vqvae":
            tokens = self._vqvae_encode(data)
        else:
            raise ValueError(f"Unknown tokenizer method: {method!r}")

        self._last_unique_tokens = int(len(np.unique(tokens)))
        return tokens

    def decode(self, tokens: np.ndarray) -> np.ndarray:
        """Reconstruct continuous values from token IDs.

        Args:
            tokens: Integer array of token IDs.

        Returns:
            Reconstructed continuous values with same dimensionality as
            the training data (1-D if fit with 1-D data, otherwise 2-D).
        """
        if not self._fitted:
            raise RuntimeError("Tokenizer not fitted. Call fit() first.")

        tokens = np.asarray(tokens, dtype=np.int64)

        method = self._config.method
        if method == "quantile":
            return self._quantile_decode(tokens)
        elif method == "kmeans":
            return self._kmeans_decode(tokens)
        elif method == "vqvae":
            return self._vqvae_decode(tokens)
        else:
            raise ValueError(f"Unknown tokenizer method: {method!r}")

    def vocab_utilization(self) -> float:
        """Fraction of vocabulary actually used in the last ``encode()`` call.

        Returns:
            Float in ``(0, 1]``.
        """
        if self._last_unique_tokens == 0:
            return 0.0
        return self._last_unique_tokens / self._config.vocab_size

    def save(self, path: str) -> None:
        """Save tokenizer state to a directory.

        Args:
            path: Directory path (will be created if needed).
        """
        if not self._fitted:
            raise RuntimeError("Tokenizer not fitted. Nothing to save.")

        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        meta: dict[str, Any] = {
            "config": asdict(self._config),
            "input_dim": self._input_dim,
        }

        method = self._config.method
        if method == "quantile":
            assert self._boundaries is not None
            assert self._bin_centers is not None
            _atomic_save_npy(save_dir / "boundaries.npy", self._boundaries)
            _atomic_save_npy(save_dir / "bin_centers.npy", self._bin_centers)
            atomic_write_text(save_dir / "meta.json", json.dumps(meta, indent=2))
        elif method == "kmeans":
            assert self._centroids is not None
            _atomic_save_npy(save_dir / "centroids.npy", self._centroids)
            atomic_write_text(save_dir / "meta.json", json.dumps(meta, indent=2))
        elif method == "vqvae":
            _check_torch()
            state_dict = {
                "encoder": self._encoder.state_dict(),
                "decoder": self._decoder.state_dict(),
                "quantizer": self._quantizer.state_dict(),
            }
            # Config committed FIRST (carrying the staged weights' hash),
            # weights renamed LAST: every crash state is consistent or fails
            # loud at load.
            atomic_checkpoint_save(state_dict, save_dir / "vqvae.pt", meta, save_dir / "meta.json")
        else:
            atomic_write_text(save_dir / "meta.json", json.dumps(meta, indent=2))

        logger.info("DiscreteTokenizer saved to %s", save_dir)

    @classmethod
    def load(cls, path: str) -> DiscreteTokenizer:
        """Load tokenizer from a previously saved directory.

        Args:
            path: Directory containing saved tokenizer state.

        Returns:
            A fitted ``DiscreteTokenizer`` instance.
        """
        load_dir = Path(path)
        meta = json.loads((load_dir / "meta.json").read_text())
        config = TokenizerConfig(**meta["config"])
        input_dim: int = meta["input_dim"]

        tok = cls(config)
        tok._input_dim = input_dim

        method = config.method
        if method == "quantile":
            tok._boundaries = np.load(load_dir / "boundaries.npy")
            tok._bin_centers = np.load(load_dir / "bin_centers.npy")
        elif method == "kmeans":
            tok._centroids = np.load(load_dir / "centroids.npy")
        elif method == "vqvae":
            _check_torch()
            device = _get_device()
            weights_path = load_dir / "vqvae.pt"
            expected_sha256 = meta.get("weights_sha256")
            if expected_sha256 is not None:
                actual_sha256 = sha256_file(weights_path)
                if actual_sha256 != expected_sha256:
                    raise CheckpointIntegrityError(
                        f"discrete_tokenizer (vqvae) checkpoint at {load_dir}: "
                        f"weights_sha256 mismatch (config expects {expected_sha256}, "
                        f"weights file hashes to {actual_sha256}) — meta.json and "
                        "vqvae.pt come from different save() calls (mixed-write window)"
                    )
            # else: legacy artifact saved before weights_sha256 existed — load as before.

            tok._encoder = _VQVAEEncoder(input_dim, config.embedding_dim)
            tok._decoder = _VQVAEDecoder(config.embedding_dim, input_dim)
            tok._quantizer = _VectorQuantizer(
                config.vocab_size,
                config.embedding_dim,
                config.commitment_cost,
                config.ema_decay,
            )
            state = torch.load(weights_path, map_location=device, weights_only=True)
            tok._encoder.load_state_dict(state["encoder"])
            tok._decoder.load_state_dict(state["decoder"])
            tok._quantizer.load_state_dict(state["quantizer"])
            tok._encoder.to(device).eval()
            tok._decoder.to(device).eval()
            tok._quantizer.to(device).eval()

        tok._fitted = True
        logger.info("DiscreteTokenizer loaded from %s", load_dir)
        return tok

    # ---------------------------------------------------------------
    # Quantile tokenization
    # ---------------------------------------------------------------

    def _fit_quantile(self, data: np.ndarray) -> None:
        """Compute quantile bin boundaries from training data."""
        flat = data.ravel()
        # Compute quantile boundaries (vocab_size - 1 internal edges)
        quantiles = np.linspace(0, 100, self._config.vocab_size + 1)
        edges = np.percentile(flat, quantiles)
        # Deduplicate edges (constant regions collapse)
        edges = np.unique(edges)
        self._boundaries = edges

        # Bin centers = midpoint of each bin
        centers = (edges[:-1] + edges[1:]) / 2.0
        self._bin_centers = centers

    def _quantile_encode(self, data: np.ndarray) -> np.ndarray:
        """Assign each value to its quantile bin."""
        assert self._boundaries is not None
        flat = data.ravel()
        # np.searchsorted returns index in [0, len(edges)]
        tokens = np.searchsorted(self._boundaries, flat, side="right") - 1
        max_idx = len(self._bin_centers) - 1  # type: ignore[arg-type]
        tokens = np.clip(tokens, 0, max_idx)
        return tokens.astype(np.int64)

    def _quantile_decode(self, tokens: np.ndarray) -> np.ndarray:
        """Reconstruct from bin centers."""
        assert self._bin_centers is not None
        tokens_clipped = np.clip(tokens, 0, len(self._bin_centers) - 1)
        return np.asarray(self._bin_centers[tokens_clipped])

    # ---------------------------------------------------------------
    # K-means tokenization (pure numpy)
    # ---------------------------------------------------------------

    def _fit_kmeans(self, data: np.ndarray) -> None:
        """Run k-means clustering on training data (pure numpy)."""
        k = self._config.vocab_size
        n = data.shape[0]
        rng = np.random.default_rng(42)

        # Initialize centroids via random selection (no replacement)
        init_idx = rng.choice(n, size=min(k, n), replace=False)
        centroids = data[init_idx].copy()

        # Pad if fewer samples than k
        if len(centroids) < k:
            extra = rng.standard_normal((k - len(centroids), data.shape[1]))
            centroids = np.vstack([centroids, extra])

        for _ in range(self._config.kmeans_max_iter):
            # Assign each point to nearest centroid
            # distances: (N, k)
            dists = np.sum((data[:, None, :] - centroids[None, :, :]) ** 2, axis=2)
            assignments = np.argmin(dists, axis=1)

            # Update centroids
            new_centroids = np.empty_like(centroids)
            for j in range(k):
                mask = assignments == j
                if mask.any():
                    new_centroids[j] = data[mask].mean(axis=0)
                else:
                    # Dead centroid -- reinitialize randomly
                    new_centroids[j] = data[rng.integers(0, n)]

            # Check convergence
            shift = np.max(np.abs(new_centroids - centroids))
            centroids = new_centroids
            if shift < 1e-8:
                break

        self._centroids = centroids

    def _kmeans_encode(self, data: np.ndarray) -> np.ndarray:
        """Assign each point to nearest centroid."""
        assert self._centroids is not None
        dists = np.sum((data[:, None, :] - self._centroids[None, :, :]) ** 2, axis=2)
        tokens = np.argmin(dists, axis=1)
        return np.asarray(tokens.astype(np.int64))

    def _kmeans_decode(self, tokens: np.ndarray) -> np.ndarray:
        """Return centroid values."""
        assert self._centroids is not None
        tokens_clipped = np.clip(tokens, 0, len(self._centroids) - 1)
        return np.asarray(self._centroids[tokens_clipped])

    # ---------------------------------------------------------------
    # VQ-VAE tokenization (torch)
    # ---------------------------------------------------------------

    def _fit_vqvae(self, data: np.ndarray) -> None:
        """Train a VQ-VAE on the data."""
        _check_torch()
        device = _get_device()

        input_dim = data.shape[1]
        cfg = self._config

        self._encoder = _VQVAEEncoder(input_dim, cfg.embedding_dim).to(device)
        self._decoder = _VQVAEDecoder(cfg.embedding_dim, input_dim).to(device)
        self._quantizer = _VectorQuantizer(
            cfg.vocab_size, cfg.embedding_dim, cfg.commitment_cost, cfg.ema_decay
        ).to(device)

        params = (
            list(self._encoder.parameters())
            + list(self._decoder.parameters())
            + list(self._quantizer.parameters())
        )
        optimizer = torch.optim.Adam(params, lr=1e-3)

        X_tensor = torch.tensor(data, dtype=torch.float32).to(device)

        batch_size = min(256, len(data))

        for epoch in range(cfg.n_epochs):
            perm = torch.randperm(len(data), device=device)
            epoch_loss = 0.0
            n_batches = 0

            self._encoder.train()
            self._decoder.train()
            self._quantizer.train()

            for i in range(0, len(data), batch_size):
                idx = perm[i : i + batch_size]
                batch = X_tensor[idx]

                z = self._encoder(batch)
                quantized, vq_loss, _indices = self._quantizer(z)
                recon = self._decoder(quantized)

                recon_loss = F.mse_loss(recon, batch)
                loss = recon_loss + vq_loss

                optimizer.zero_grad()
                loss.backward()
                optimizer.step()

                epoch_loss += loss.item()
                n_batches += 1

            if (epoch + 1) % max(cfg.n_epochs // 5, 1) == 0:
                logger.info(
                    "VQ-VAE epoch %d/%d loss=%.4f",
                    epoch + 1,
                    cfg.n_epochs,
                    epoch_loss / max(n_batches, 1),
                )

        self._encoder.eval()
        self._decoder.eval()
        self._quantizer.eval()

    def _vqvae_encode(self, data: np.ndarray) -> np.ndarray:
        """Encode via VQ-VAE encoder + quantizer."""
        _check_torch()
        device = _get_device()
        X = torch.tensor(data, dtype=torch.float32).to(device)

        with torch.no_grad():
            z = self._encoder(X)
            _quantized, _loss, indices = self._quantizer(z)

        return np.asarray(indices.cpu().numpy().astype(np.int64))

    def _vqvae_decode(self, tokens: np.ndarray) -> np.ndarray:
        """Decode via quantizer embedding lookup + decoder."""
        _check_torch()
        device = _get_device()
        idx = torch.tensor(tokens, dtype=torch.long).to(device)

        with torch.no_grad():
            quantized = self._quantizer.embedding(idx)
            recon = self._decoder(quantized)

        result = recon.cpu().numpy()
        # Squeeze trailing dim for 1-D input data
        if self._input_dim == 1 and result.ndim == 2 and result.shape[1] == 1:
            result = result.ravel()
        return np.asarray(result)
