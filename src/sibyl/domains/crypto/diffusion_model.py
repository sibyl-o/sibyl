"""Denoising Diffusion Probabilistic Forecasting (TimeGrad) for crypto.

DDPM with GRU conditioning for probabilistic time series forecasts.
Samples K trajectories from the learned reverse process, then estimates
P(price > strike) from the empirical CDF of predicted returns.

Based on: Rasul et al. 2021 "Autoregressive Denoising Diffusion Models
for Multivariate Probabilistic Time Series Forecasting".

Integrates as a DirichletStacker expert.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import CheckpointIntegrityError, atomic_checkpoint_save, sha256_file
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

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        raise ImportError(
            "DiffusionForecaster requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


def _get_device() -> Any:
    """Get compute device, with graceful fallback."""
    try:
        from sibyl.learning.device import get_device

        return get_device()
    except ImportError:
        if torch is not None and torch.cuda.is_available():
            return torch.device("cuda")
        return torch.device("cpu") if torch is not None else "cpu"


@dataclass
class DiffusionConfig:
    """Configuration for TimeGrad diffusion model.

    Parameters
    ----------
    lookback : int
        Number of timesteps in the input sequence.
    hidden_dim : int
        GRU hidden state dimension and denoising MLP width.
    n_gru_layers : int
        Number of GRU layers for sequence encoding.
    n_diffusion_steps : int
        T — number of diffusion steps for training (forward process).
    n_inference_steps : int
        Number of steps for DDIM accelerated reverse sampling.
    n_samples : int
        K — number of trajectories sampled for probability estimation.
    beta_start : float
        Starting noise level for linear beta schedule.
    beta_end : float
        Ending noise level for linear beta schedule.
    dropout : float
        Dropout rate in GRU and denoising network.
    n_epochs : int
        Default number of training epochs.
    batch_size : int
        Default batch size for training.
    lr : float
        Default learning rate for Adam optimizer.
    """

    lookback: int = 30
    hidden_dim: int = 64
    n_gru_layers: int = 2
    n_diffusion_steps: int = 100
    n_inference_steps: int = 50
    n_samples: int = 100
    beta_start: float = 0.0001
    beta_end: float = 0.02
    dropout: float = 0.1
    n_epochs: int = 50
    batch_size: int = 32
    lr: float = 1e-3


class _NoiseSchedule(_BaseModule):  # type: ignore[valid-type, misc]
    """Linear beta noise schedule for DDPM.

    Pre-computes all diffusion constants as registered buffers so they
    move correctly with ``.to(device)`` calls:
    - beta_t: noise added at step t
    - alpha_t: 1 - beta_t
    - alpha_bar_t: cumulative product of alpha
    - sqrt_alpha_bar_t, sqrt_one_minus_alpha_bar_t: for q(x_t | x_0)
    """

    def __init__(self, n_steps: int, beta_start: float, beta_end: float) -> None:
        _check_torch()
        super().__init__()
        self.n_steps = n_steps

        # Linear schedule — register as buffers for proper .to(device) behavior
        betas = torch.linspace(beta_start, beta_end, n_steps)
        alphas = 1.0 - betas
        alpha_bar = torch.cumprod(alphas, dim=0)

        self.register_buffer("betas", betas)
        self.register_buffer("alphas", alphas)
        self.register_buffer("alpha_bar", alpha_bar)
        self.register_buffer("sqrt_alpha_bar", torch.sqrt(alpha_bar))
        self.register_buffer("sqrt_one_minus_alpha_bar", torch.sqrt(1.0 - alpha_bar))


class _DenoisingNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Noise prediction network epsilon_theta(x_t, t, h).

    Takes noisy sample x_t, diffusion timestep t, and GRU-encoded
    context h to predict the added noise epsilon.

    Architecture:
    - Sinusoidal timestep embedding (Transformer-style)
    - Concatenate [x_t, time_emb, h]
    - 3-layer MLP with GELU activations
    """

    def __init__(self, hidden_dim: int, time_dim: int = 32) -> None:
        super().__init__()
        self.time_dim = time_dim

        # Sinusoidal embedding projection
        self.time_mlp = nn.Sequential(
            nn.Linear(time_dim, hidden_dim),
            nn.GELU(),
        )

        # Denoising MLP: [x_t(1) + h(H) + time_emb(H)] -> noise(1)
        self.net = nn.Sequential(
            nn.Linear(1 + hidden_dim + hidden_dim, hidden_dim),
            nn.GELU(),
            nn.Linear(hidden_dim, hidden_dim),
            nn.GELU(),
            nn.Linear(hidden_dim, 1),
        )

    def _sinusoidal_embedding(self, t: torch.Tensor) -> torch.Tensor:
        """Sinusoidal positional embedding for timesteps.

        Parameters
        ----------
        t : torch.Tensor
            Integer timesteps, shape (B,).

        Returns
        -------
        torch.Tensor
            Embedding, shape (B, time_dim).
        """
        half_dim = self.time_dim // 2
        emb_scale = math.log(10000.0) / max(half_dim - 1, 1)
        emb = torch.exp(torch.arange(half_dim, device=t.device, dtype=torch.float32) * -emb_scale)
        emb = t.float().unsqueeze(1) * emb.unsqueeze(0)  # (B, half_dim)
        emb = torch.cat([torch.sin(emb), torch.cos(emb)], dim=1)  # (B, time_dim)
        return emb

    def forward(
        self,
        x_t: torch.Tensor,
        t: torch.Tensor,
        h: torch.Tensor,
    ) -> torch.Tensor:
        """Predict noise from noisy sample, timestep, and condition.

        Parameters
        ----------
        x_t : torch.Tensor
            Noisy target, shape (B, 1).
        t : torch.Tensor
            Diffusion timesteps, shape (B,).
        h : torch.Tensor
            GRU context vector, shape (B, H).

        Returns
        -------
        torch.Tensor
            Predicted noise, shape (B, 1).
        """
        t_emb = self._sinusoidal_embedding(t)  # (B, time_dim)
        t_emb = self.time_mlp(t_emb)  # (B, H)
        inp = torch.cat([x_t, t_emb, h], dim=1)  # (B, 1 + H + H)
        return self.net(inp)  # type: ignore[no-any-return]  # (B, 1)


class _GRUEncoder(_BaseModule):  # type: ignore[valid-type, misc]
    """GRU encoder for sequence conditioning.

    Encodes the feature sequence (B, L, F) into a fixed-length context
    vector (B, H) using the last hidden state of a multi-layer GRU.

    Parameters
    ----------
    input_dim : int
        Number of input features per timestep.
    hidden_dim : int
        GRU hidden state dimension.
    n_layers : int
        Number of stacked GRU layers.
    dropout : float
        Dropout between GRU layers (applied when n_layers > 1).
    """

    def __init__(
        self,
        input_dim: int,
        hidden_dim: int,
        n_layers: int = 2,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.gru = nn.GRU(
            input_size=input_dim,
            hidden_size=hidden_dim,
            num_layers=n_layers,
            batch_first=True,
            dropout=dropout if n_layers > 1 else 0.0,
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Encode sequence to context vector.

        Parameters
        ----------
        x : torch.Tensor
            Input sequence, shape (B, L, F).

        Returns
        -------
        torch.Tensor
            Context vector from last GRU hidden state, shape (B, H).
        """
        _, h_n = self.gru(x)  # h_n: (n_layers, B, H)
        return h_n[-1]  # type: ignore[no-any-return]  # Last layer's hidden state: (B, H)


class _DiffusionNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Combined GRU encoder + noise schedule + denoising network.

    Training: Encode x_seq with GRU, add noise to x_target at random t,
    predict noise with denoiser conditioned on h. Loss = MSE(eps, eps_pred).

    Inference: DDIM reverse process — start from Gaussian noise, iteratively
    denoise conditioned on GRU encoding of x_seq.

    Parameters
    ----------
    input_dim : int
        Number of features per timestep.
    config : DiffusionConfig
        Model configuration.
    """

    def __init__(self, input_dim: int, config: DiffusionConfig) -> None:
        super().__init__()
        self.config = config

        self.encoder = _GRUEncoder(
            input_dim=input_dim,
            hidden_dim=config.hidden_dim,
            n_layers=config.n_gru_layers,
            dropout=config.dropout,
        )
        self.denoiser = _DenoisingNetwork(
            hidden_dim=config.hidden_dim,
        )
        # _NoiseSchedule is an nn.Module with registered buffers,
        # so its tensors move automatically with .to(device).
        self.schedule = _NoiseSchedule(
            n_steps=config.n_diffusion_steps,
            beta_start=config.beta_start,
            beta_end=config.beta_end,
        )

    def forward(
        self,
        x_seq: torch.Tensor,
        x_target: torch.Tensor,
    ) -> torch.Tensor:
        """Training forward: add noise to target, predict it, return MSE loss.

        Parameters
        ----------
        x_seq : torch.Tensor
            Feature sequence, shape (B, L, F).
        x_target : torch.Tensor
            Target values, shape (B,).

        Returns
        -------
        torch.Tensor
            Scalar MSE loss.
        """
        B = x_seq.shape[0]
        device = x_seq.device

        # Encode conditioning sequence
        h = self.encoder(x_seq)  # (B, H)

        # Sample random timesteps
        t = torch.randint(0, self.config.n_diffusion_steps, (B,), device=device)

        # Sample noise
        eps = torch.randn(B, 1, device=device)

        # Forward diffusion: q(x_t | x_0) = sqrt(alpha_bar_t) * x_0 + sqrt(1 - alpha_bar_t) * eps
        x_0 = x_target.unsqueeze(1)  # (B, 1)
        sqrt_ab = self.schedule.sqrt_alpha_bar[t].unsqueeze(1)  # (B, 1)
        sqrt_omab = self.schedule.sqrt_one_minus_alpha_bar[t].unsqueeze(1)  # (B, 1)
        x_t = sqrt_ab * x_0 + sqrt_omab * eps

        # Predict noise
        eps_pred = self.denoiser(x_t, t, h)  # (B, 1)

        # MSE loss
        loss: torch.Tensor = F.mse_loss(eps_pred, eps)
        return loss

    @torch.no_grad()
    def sample(
        self,
        x_seq: torch.Tensor,
        n_samples: int,
    ) -> torch.Tensor:
        """DDIM reverse sampling conditioned on encoded sequence.

        Generates K trajectory samples by running the reverse diffusion
        process with evenly-spaced DDIM steps for acceleration.

        Parameters
        ----------
        x_seq : torch.Tensor
            Feature sequence, shape (B, L, F).
        n_samples : int
            Number of trajectories (K) to sample per input.

        Returns
        -------
        torch.Tensor
            Sampled values, shape (B, K).
        """
        B = x_seq.shape[0]
        device = x_seq.device

        # Encode once, expand for K samples
        h = self.encoder(x_seq)  # (B, H)
        h = h.unsqueeze(1).expand(B, n_samples, -1).reshape(B * n_samples, -1)

        # Start from pure noise
        x_t = torch.randn(B * n_samples, 1, device=device)

        # DDIM schedule: evenly spaced subset of diffusion steps
        T = self.config.n_diffusion_steps
        n_inf = min(self.config.n_inference_steps, T)
        step_size = max(T // n_inf, 1)
        timesteps = list(range(T - 1, -1, -step_size))

        for i, t_val in enumerate(timesteps):
            t = torch.full((B * n_samples,), t_val, device=device, dtype=torch.long)

            # Predict noise at this step
            eps_pred = self.denoiser(x_t, t, h)

            # DDIM update
            alpha_bar_t = self.schedule.alpha_bar[t_val]
            sqrt_ab = torch.sqrt(alpha_bar_t)
            sqrt_omab = torch.sqrt(1.0 - alpha_bar_t)

            # Predicted x_0
            x_0_pred = (x_t - sqrt_omab * eps_pred) / sqrt_ab.clamp(min=1e-8)

            if i < len(timesteps) - 1:
                # Next step
                t_next = timesteps[i + 1]
                alpha_bar_next = self.schedule.alpha_bar[t_next]
                sqrt_ab_next = torch.sqrt(alpha_bar_next)
                sqrt_omab_next = torch.sqrt(1.0 - alpha_bar_next)

                # DDIM deterministic step (eta=0)
                x_t = sqrt_ab_next * x_0_pred + sqrt_omab_next * eps_pred
            else:
                x_t = x_0_pred

        # Reshape: (B*K, 1) -> (B, K)
        samples = x_t.squeeze(1).reshape(B, n_samples)
        return samples


class DiffusionForecaster(SequenceExpert):
    """TimeGrad diffusion model for crypto probability prediction.

    DirichletStacker expert interface. Encodes feature sequences with GRU,
    then samples K trajectories from the learned reverse diffusion process.
    P(YES) = fraction of trajectories where predicted value > 0.5.

    Parameters
    ----------
    input_dim : int
        Number of features per timestep.
    config : DiffusionConfig | None
        Model configuration. Uses defaults if None.
    """

    def __init__(
        self,
        input_dim: int = 97,
        config: DiffusionConfig | None = None,
    ) -> None:
        _check_torch()
        self.config = config or DiffusionConfig()
        self.input_dim = input_dim

        self._net = _DiffusionNetwork(input_dim, self.config)
        self._device = _get_device()
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        """Whether the model has been trained."""
        return self._fitted

    @property
    def lookback(self) -> int:
        """Sequence length expected by the model."""
        return self.config.lookback

    def fit(self, X: np.ndarray, y: np.ndarray) -> list[float]:
        """Train on sequences with targets.

        Parameters
        ----------
        X : np.ndarray
            Feature sequences, shape (N, L, F).
        y : np.ndarray
            Target values, shape (N,).

        Returns
        -------
        list[float]
            Per-epoch average training losses.
        """
        _check_torch()
        from torch.utils.data import DataLoader, TensorDataset

        device = self._device
        self._net.to(device)

        X_t = torch.nan_to_num(
            torch.from_numpy(X.astype(np.float32)),
            nan=0.0,
        ).to(device)
        y_t = torch.from_numpy(y.astype(np.float32)).to(device)

        dataset = TensorDataset(X_t, y_t)
        loader = DataLoader(
            dataset,
            batch_size=self.config.batch_size,
            shuffle=True,
        )

        optimizer = torch.optim.Adam(self._net.parameters(), lr=self.config.lr)
        epoch_losses: list[float] = []

        self._net.train()
        for epoch in range(self.config.n_epochs):
            total_loss = 0.0
            n_batches = 0
            for xb, yb in loader:
                optimizer.zero_grad()
                loss = self._net(xb, yb)
                loss.backward()
                optimizer.step()
                total_loss += loss.item()
                n_batches += 1

            avg_loss = total_loss / max(n_batches, 1)
            epoch_losses.append(avg_loss)

            if (epoch + 1) % 10 == 0:
                logger.info(
                    "Diffusion epoch %d/%d: loss=%.4f",
                    epoch + 1,
                    self.config.n_epochs,
                    avg_loss,
                )

        self._fitted = True
        self._net.eval()
        self._net.to("cpu")
        logger.info(
            "Diffusion training complete: %d sequences, %d epochs, final_loss=%.4f",
            len(X),
            self.config.n_epochs,
            epoch_losses[-1] if epoch_losses else float("nan"),
        )
        return epoch_losses

    def predict_proba(self, X_seq: np.ndarray) -> float | np.ndarray:
        """Predict probability from sequence(s) via diffusion sampling.

        Samples K trajectories from the reverse diffusion process, conditioned
        on the GRU encoding of the input sequence. Returns the fraction of
        trajectories where predicted value > 0.5 (binary threshold).

        Parameters
        ----------
        X_seq : np.ndarray
            Feature sequence(s), shape (B, L, F) or (L, F) for single.

        Returns
        -------
        float | np.ndarray
            Probability scalar for single input, array of shape (B,) for batch.
        """
        _check_torch()

        if not self._fitted:
            raise RuntimeError("DiffusionForecaster has not been trained. Call fit() first.")

        single = X_seq.ndim == 2
        if single:
            X_seq = X_seq[np.newaxis, ...]  # (1, L, F)

        self._net.eval()
        with torch.no_grad():
            x = torch.from_numpy(X_seq.astype(np.float32))
            x = torch.nan_to_num(x, nan=0.0)

            # Sample K trajectories per input
            samples = self._net.sample(x, self.config.n_samples)  # (B, K)

            # P(YES) = fraction of samples > 0.5
            probs = (samples > 0.5).float().mean(dim=1).cpu().numpy()  # (B,)

        return float(probs[0]) if single else probs

    def predict_single(self, X_seq: np.ndarray) -> float:
        """Predict a single probability from a (lookback, features) array.

        Convenience wrapper for DirichletStacker integration.
        """
        prob = self.predict_proba(X_seq)
        if isinstance(prob, np.ndarray):
            return float(prob.item())
        return float(prob)

    def save(self, path: str) -> None:
        """Save model to directory.

        Saves network weights as ``diffusion.pt`` and config as ``config.json``.

        Parameters
        ----------
        path : str
            Directory path to save model files.
        """
        _check_torch()
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        meta = {
            "input_dim": self.input_dim,
            "fitted": self._fitted,
            **asdict(self.config),
        }
        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._net.state_dict(), save_dir / "diffusion.pt", meta, save_dir / "config.json"
        )

    @classmethod
    def load(cls, path: str) -> DiffusionForecaster:
        """Load model from directory.

        Parameters
        ----------
        path : str
            Directory path containing ``diffusion.pt`` and ``config.json``.

        Returns
        -------
        DiffusionForecaster
            Loaded model with restored weights and fitted state.
        """
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "diffusion.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"diffusion checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and diffusion.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        config = DiffusionConfig(
            lookback=meta.get("lookback", 30),
            hidden_dim=meta.get("hidden_dim", 64),
            n_gru_layers=meta.get("n_gru_layers", 2),
            n_diffusion_steps=meta.get("n_diffusion_steps", 100),
            n_inference_steps=meta.get("n_inference_steps", 50),
            n_samples=meta.get("n_samples", 5),
            beta_start=meta.get("beta_start", 0.0001),
            beta_end=meta.get("beta_end", 0.02),
            dropout=meta.get("dropout", 0.1),
            n_epochs=meta.get("n_epochs", 50),
            batch_size=meta.get("batch_size", 32),
            lr=meta.get("lr", 1e-3),
        )
        model = cls(input_dim=meta["input_dim"], config=config)
        model._net.load_state_dict(
            torch.load(
                weights_path,
                weights_only=True,
                map_location="cpu",
            ),
        )
        model._fitted = meta.get("fitted", True)
        return model
