"""Conditional autoencoder for asset pricing (Gu, Kelly, Xiu 2021).

Conditions latent factors on firm characteristics to generate time-varying
factor loadings. The model has two networks:

1. **CharacteristicNetwork**: Maps firm characteristics (P features) to
   asset-specific factor loadings (K factors). This is the "beta" network
   that makes loadings time-varying by conditioning on characteristics.

2. **FactorNetwork**: Extracts K latent factors from the cross-section of
   returns. These are shared across all assets in a given period.

Predicted return for asset i = beta_i @ factors (dot product of asset-specific
loadings with shared factors).

Training loss: MSE between predicted and actual returns. The key insight is
that factor loadings are *conditioned* on characteristics, making them
time-varying — unlike PCA or static factor models.

Reference:
    Gu, Kelly & Xiu (2021) "Autoencoder Asset Pricing Models" (JoE)

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import (
    CheckpointIntegrityError,
    atomic_checkpoint_save,
    atomic_torch_save,
    atomic_write_text,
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
    """Raise ImportError if torch is not available."""
    if torch is None:
        msg = "ConditionalAutoencoder requires PyTorch. Install with: pip install 'sibyl[deep]'"
        raise ImportError(msg)


@dataclass(frozen=True)
class ConditionalAEConfig:
    """Configuration for the conditional autoencoder.

    Attributes:
        n_factors: Number of latent factors (K).
        char_hidden_dims: Hidden layer dimensions for the characteristic
            (beta) network that maps P characteristics -> K loadings.
        factor_hidden_dims: Hidden layer dimensions for the factor network
            that maps N returns -> K latent factors.
        dropout: Dropout rate applied between hidden layers.
        learning_rate: Adam optimizer learning rate.
        n_epochs: Maximum number of training epochs.
        batch_size: Mini-batch size (number of time periods per batch).
        weight_decay: L2 regularization on network weights.
        patience: Early stopping patience (epochs without improvement).
    """

    n_factors: int = 5
    char_hidden_dims: tuple[int, ...] = (64, 32)
    factor_hidden_dims: tuple[int, ...] = (32,)
    dropout: float = 0.1
    learning_rate: float = 5e-4
    n_epochs: int = 100
    batch_size: int = 256
    weight_decay: float = 1e-5
    patience: int = 10


class _CharacteristicNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Maps firm characteristics to factor loadings (beta).

    Input:  (N, P) — N assets, P characteristics
    Output: (N, K) — N assets, K factor loadings
    """

    def __init__(
        self,
        n_characteristics: int,
        n_factors: int,
        hidden_dims: tuple[int, ...] = (64, 32),
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        layers: list[Any] = []
        prev_dim = n_characteristics

        for h_dim in hidden_dims:
            layers.append(nn.Linear(prev_dim, h_dim))
            layers.append(nn.BatchNorm1d(h_dim))
            layers.append(nn.ReLU())
            layers.append(nn.Dropout(dropout))
            prev_dim = h_dim

        layers.append(nn.Linear(prev_dim, n_factors))
        self.net = nn.Sequential(*layers)

    def forward(self, characteristics: Any) -> Any:
        """(N, P) -> (N, K) factor loadings."""
        return self.net(characteristics)


class _FactorNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Extracts latent factors from the cross-section of returns.

    Input:  (N, 1) — N asset returns for one time period
    Output: (K,)   — K latent factors (shared across all assets)

    The factor network maps from a single return column to K factors.
    It acts as the "encoder" that discovers the latent factor structure
    from the cross-section of realized returns.
    """

    def __init__(
        self,
        n_assets: int,
        n_factors: int,
        hidden_dims: tuple[int, ...] = (32,),
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        layers: list[Any] = []
        prev_dim = n_assets

        for h_dim in hidden_dims:
            layers.append(nn.Linear(prev_dim, h_dim))
            layers.append(nn.ReLU())
            layers.append(nn.Dropout(dropout))
            prev_dim = h_dim

        layers.append(nn.Linear(prev_dim, n_factors))
        self.net = nn.Sequential(*layers)

    def forward(self, returns_cross_section: Any) -> Any:
        """(N,) or (1, N) -> (K,) latent factors."""
        return self.net(returns_cross_section)


class ConditionalAutoencoder:
    """Conditional autoencoder for asset pricing.

    Implements the Gu-Kelly-Xiu (2021) architecture where factor loadings
    are conditioned on firm characteristics, producing time-varying betas.

    Parameters
    ----------
    config : ConditionalAEConfig or None
        Model configuration. Uses defaults if None.

    Example
    -------
    >>> config = ConditionalAEConfig(n_factors=3, n_epochs=50)
    >>> model = ConditionalAutoencoder(config)
    >>> # characteristics: (T, N, P), returns: (T, N)
    >>> history = model.fit(characteristics, returns)
    >>> predicted = model.predict_returns(characteristics)
    """

    def __init__(self, config: ConditionalAEConfig | None = None) -> None:
        _check_torch()
        self.config = config or ConditionalAEConfig()
        self._char_net: Any = None
        self._factor_net: Any = None
        self._fitted = False
        self._n_characteristics: int = 0
        self._n_assets: int = 0
        # Use MPS on Apple Silicon, CUDA on NVIDIA, fallback to CPU
        from sibyl.learning.device import get_device

        self._device: Any = get_device()

    def _build_networks(self, n_characteristics: int, n_assets: int) -> None:
        """Initialize the two sub-networks."""
        self._n_characteristics = n_characteristics
        self._n_assets = n_assets

        self._char_net = _CharacteristicNetwork(
            n_characteristics=n_characteristics,
            n_factors=self.config.n_factors,
            hidden_dims=self.config.char_hidden_dims,
            dropout=self.config.dropout,
        ).to(self._device)

        self._factor_net = _FactorNetwork(
            n_assets=n_assets,
            n_factors=self.config.n_factors,
            hidden_dims=self.config.factor_hidden_dims,
            dropout=self.config.dropout,
        ).to(self._device)

    def fit(
        self,
        characteristics: np.ndarray,
        returns: np.ndarray,
    ) -> dict[str, list[float]]:
        """Train the conditional autoencoder.

        Parameters
        ----------
        characteristics : np.ndarray
            Firm characteristics, shape (T, N, P) where T = time periods,
            N = number of assets, P = number of characteristics.
        returns : np.ndarray
            Asset returns, shape (T, N).

        Returns
        -------
        dict
            Training history with key ``"loss"`` mapping to per-epoch
            MSE losses.
        """
        _check_torch()

        characteristics = np.nan_to_num(characteristics.astype(np.float32), nan=0.0)
        returns = np.nan_to_num(returns.astype(np.float32), nan=0.0)

        T, N, P = characteristics.shape
        self._build_networks(n_characteristics=P, n_assets=N)

        assert self._char_net is not None
        assert self._factor_net is not None

        optimizer = torch.optim.Adam(
            list(self._char_net.parameters()) + list(self._factor_net.parameters()),
            lr=self.config.learning_rate,
            weight_decay=self.config.weight_decay,
        )

        history: dict[str, list[float]] = {"loss": []}
        best_loss = float("inf")
        patience_counter = 0

        for epoch in range(self.config.n_epochs):
            self._char_net.train()
            self._factor_net.train()

            # Sequential batching — DO NOT shuffle time periods.
            # Gu-Kelly-Xiu (2021) requires chronological batches because
            # the FactorNetwork extracts factors from the contemporaneous
            # cross-section of returns. Shuffling pairs characteristics[t]
            # with returns[t'] where t != t', violating temporal causality.
            epoch_loss = 0.0
            n_batches = 0

            for start in range(0, T, self.config.batch_size):
                batch_idx = list(range(start, min(start + self.config.batch_size, T)))
                batch_chars = torch.from_numpy(characteristics[batch_idx]).to(
                    self._device
                )  # (B, N, P)
                batch_returns = torch.from_numpy(returns[batch_idx]).to(self._device)  # (B, N)

                B = batch_chars.shape[0]

                # Characteristic network: (B, N, P) -> (B, N, K)
                # Process all assets across all batch periods
                chars_flat = batch_chars.reshape(B * N, P)  # (B*N, P)
                betas_flat = self._char_net(chars_flat)  # (B*N, K)
                betas = betas_flat.reshape(B, N, self.config.n_factors)

                # Factor network: extract factors from return cross-section
                # Input: (B, N) returns -> (B, K) factors
                factors = self._factor_net(batch_returns)  # (B, K)

                # Predicted returns: sum_k beta_{i,k} * factor_k
                # betas: (B, N, K), factors: (B, K) -> (B, N)
                predicted = torch.einsum("bnk,bk->bn", betas, factors)

                loss = nn.functional.mse_loss(predicted, batch_returns)

                optimizer.zero_grad()
                loss.backward()
                optimizer.step()

                epoch_loss += loss.item()
                n_batches += 1

            avg_loss = epoch_loss / max(n_batches, 1)
            history["loss"].append(avg_loss)

            # Early stopping
            if avg_loss < best_loss:
                best_loss = avg_loss
                patience_counter = 0
            else:
                patience_counter += 1
                if patience_counter >= self.config.patience:
                    logger.info(
                        "Early stopping at epoch %d (patience=%d)",
                        epoch + 1,
                        self.config.patience,
                    )
                    break

        self._fitted = True
        logger.info(
            "ConditionalAutoencoder trained: %d epochs, final loss=%.6f",
            len(history["loss"]),
            history["loss"][-1],
        )
        return history

    def predict_returns(self, characteristics: np.ndarray) -> np.ndarray:
        """Predict returns given firm characteristics.

        Uses the most recent factor estimates. For multi-period prediction,
        pass characteristics with shape (T, N, P).

        Parameters
        ----------
        characteristics : np.ndarray
            Shape (T, N, P) or (N, P) for a single period.

        Returns
        -------
        np.ndarray
            Predicted returns, shape (T, N) or (N,).
        """
        _check_torch()
        if not self._fitted:
            msg = "Model not fitted. Call fit() first."
            raise RuntimeError(msg)

        single = characteristics.ndim == 2
        if single:
            characteristics = characteristics[np.newaxis, ...]

        characteristics = np.nan_to_num(characteristics.astype(np.float32), nan=0.0)
        T, N, P = characteristics.shape

        assert self._char_net is not None
        assert self._factor_net is not None

        self._char_net.eval()
        self._factor_net.eval()

        with torch.no_grad():
            chars_t = torch.from_numpy(characteristics).to(self._device)
            chars_flat = chars_t.reshape(T * N, P)
            betas_flat = self._char_net(chars_flat)
            betas = betas_flat.reshape(T, N, self.config.n_factors)  # (T, N, K)

            # Use unit factors for prediction when no returns available
            # The factor loadings themselves encode the expected return
            # structure
            factors = (
                torch.ones(T, self.config.n_factors, device=self._device) / self.config.n_factors
            )

            predicted = torch.einsum("tnk,tk->tn", betas, factors)

        result = predicted.cpu().numpy()
        return np.asarray(result[0]) if single else np.asarray(result)

    def extract_factors(self, returns: np.ndarray) -> np.ndarray:
        """Extract latent factors from a cross-section of returns.

        Parameters
        ----------
        returns : np.ndarray
            Shape (T, N) or (N,) for a single period.

        Returns
        -------
        np.ndarray
            Latent factors, shape (T, K) or (K,).
        """
        _check_torch()
        if not self._fitted:
            msg = "Model not fitted. Call fit() first."
            raise RuntimeError(msg)

        single = returns.ndim == 1
        if single:
            returns = returns[np.newaxis, :]

        returns = np.nan_to_num(returns.astype(np.float32), nan=0.0)

        assert self._factor_net is not None
        self._factor_net.eval()

        with torch.no_grad():
            r_t = torch.from_numpy(returns).to(self._device)
            factors = self._factor_net(r_t)  # (T, K)

        result = factors.cpu().numpy()
        return np.asarray(result[0] if single else result)

    def factor_loadings(self, characteristics: np.ndarray) -> np.ndarray:
        """Compute factor loadings (betas) for given characteristics.

        Parameters
        ----------
        characteristics : np.ndarray
            Shape (N, P) for N assets with P characteristics.

        Returns
        -------
        np.ndarray
            Factor loadings, shape (N, K).
        """
        _check_torch()
        if not self._fitted:
            msg = "Model not fitted. Call fit() first."
            raise RuntimeError(msg)

        characteristics = np.nan_to_num(characteristics.astype(np.float32), nan=0.0)

        assert self._char_net is not None
        self._char_net.eval()

        with torch.no_grad():
            chars_t = torch.from_numpy(characteristics).to(self._device)
            betas = self._char_net(chars_t)  # (N, K)

        return np.asarray(betas.cpu().numpy())

    def save(self, path: str) -> None:
        """Save model weights and config to directory."""
        _check_torch()
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        meta = {
            "n_factors": self.config.n_factors,
            "char_hidden_dims": list(self.config.char_hidden_dims),
            "factor_hidden_dims": list(self.config.factor_hidden_dims),
            "dropout": self.config.dropout,
            "learning_rate": self.config.learning_rate,
            "n_epochs": self.config.n_epochs,
            "batch_size": self.config.batch_size,
            "weight_decay": self.config.weight_decay,
            "patience": self.config.patience,
            "fitted": self._fitted,
            "n_characteristics": self._n_characteristics,
            "n_assets": self._n_assets,
        }

        if self._char_net is not None and self._factor_net is not None:
            # factor_net.pt is a RESIDUAL extra file (brief: multi-file sites
            # don't force into the 2-file helper) — written FIRST, atomic on
            # its own via atomic_torch_save, whose returned hash we stamp
            # into meta as "factor_net_sha256" BEFORE the pair commit below.
            # Ordering analysis: a crash after this rename but before the
            # config commit leaves a NEW factor_net.pt beside an OLD config
            # still carrying the OLD factor_net hash — loud mismatch at load
            # (below). A crash between the config commit and the char_net
            # rename is caught by the PRIMARY (char_net) hash check. So every
            # crash state is loud-or-consistent; only a legacy config (no
            # factor_net_sha256 key) takes the documented one-shot legacy
            # branch, same accepted class as #2101's transition.
            # _build_networks always constructs both nets together, so this
            # branch covers every fitted model.
            factor_net_sha256 = atomic_torch_save(
                self._factor_net.state_dict(), save_dir / "factor_net.pt"
            )
            meta["factor_net_sha256"] = factor_net_sha256

            # Config committed FIRST (carrying the staged weights' hash),
            # weights renamed LAST: every crash state is consistent or fails
            # loud at load.
            atomic_checkpoint_save(
                self._char_net.state_dict(),
                save_dir / "char_net.pt",
                meta,
                save_dir / "config.json",
            )
        else:
            # Unfitted model: no weights to save at all.
            atomic_write_text(save_dir / "config.json", json.dumps(meta, indent=2))

    @classmethod
    def load(cls, path: str) -> ConditionalAutoencoder:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        char_net_weights_path = load_dir / "char_net.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None and char_net_weights_path.exists():
            actual_sha256 = sha256_file(char_net_weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"conditional_autoencoder checkpoint at {load_dir}: weights_sha256 "
                    f"mismatch (config expects {expected_sha256}, weights file hashes "
                    f"to {actual_sha256}) — config.json and char_net.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed, or an
        # unfitted model with no weights file — load as before.

        factor_net_weights_path = load_dir / "factor_net.pt"
        expected_factor_net_sha256 = meta.get("factor_net_sha256")
        if expected_factor_net_sha256 is not None and factor_net_weights_path.exists():
            actual_factor_net_sha256 = sha256_file(factor_net_weights_path)
            if actual_factor_net_sha256 != expected_factor_net_sha256:
                raise CheckpointIntegrityError(
                    f"conditional_autoencoder checkpoint at {load_dir}: "
                    f"factor_net_sha256 mismatch (config expects "
                    f"{expected_factor_net_sha256}, weights file hashes to "
                    f"{actual_factor_net_sha256}) — config.json and factor_net.pt come "
                    "from different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before factor_net_sha256 existed, or an
        # unfitted model with no weights file — load as before.

        config = ConditionalAEConfig(
            n_factors=meta["n_factors"],
            char_hidden_dims=tuple(meta["char_hidden_dims"]),
            factor_hidden_dims=tuple(meta["factor_hidden_dims"]),
            dropout=meta["dropout"],
            learning_rate=meta["learning_rate"],
            n_epochs=meta["n_epochs"],
            batch_size=meta["batch_size"],
            weight_decay=meta.get("weight_decay", 1e-5),
            patience=meta.get("patience", 10),
        )
        model = cls(config)
        model._n_characteristics = meta["n_characteristics"]
        model._n_assets = meta["n_assets"]

        if meta["n_characteristics"] > 0 and meta["n_assets"] > 0:
            model._build_networks(meta["n_characteristics"], meta["n_assets"])
            model._char_net.load_state_dict(
                torch.load(
                    char_net_weights_path,
                    weights_only=True,
                    map_location="cpu",
                ),
            )
            model._factor_net.load_state_dict(
                torch.load(
                    factor_net_weights_path,
                    weights_only=True,
                    map_location="cpu",
                ),
            )

        model._fitted = meta.get("fitted", True)
        return model

    @property
    def is_fitted(self) -> bool:
        """Whether the model has been trained."""
        return self._fitted
