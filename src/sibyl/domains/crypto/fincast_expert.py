"""FinCast financial foundation model expert for crypto prediction.

Wrapper for foundation time series models (FinCast, Moirai, TimesFM).
Provides zero-shot or fine-tuned predictions as a DirichletStacker expert.

Primary: FinCast (Zhu et al. 2025, arxiv:2508.19609) -- 1B-param MoE
financial foundation model.
Fallback: Lightweight local decoder-only transformer when no pretrained
weights are available.

Requires: ``torch>=2.0``, optionally ``transformers>=4.35`` for HF models.
"""

from __future__ import annotations

import json
import logging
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
        raise ImportError("FinCastExpert requires PyTorch. Install with: pip install 'sibyl[deep]'")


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
class FinCastConfig:
    """Configuration for FinCast expert."""

    lookback: int = 30
    d_model: int = 64  # Small local model (full FinCast uses 2048)
    n_layers: int = 4
    n_heads: int = 4
    d_ff: int = 128
    dropout: float = 0.1
    n_epochs: int = 30
    batch_size: int = 32
    lr: float = 1e-4
    model_source: str = "local"  # "local", "huggingface", "checkpoint"
    hf_model_name: str = ""  # e.g. "fincast/fincast-1b"
    checkpoint_path: str = ""
    use_lora: bool = False
    lora_rank: int = 8


# ---------------------------------------------------------------------------
# Local decoder-only transformer (fallback when no pretrained weights)
# ---------------------------------------------------------------------------


class _LocalDecoderTransformer(_BaseModule):  # type: ignore[valid-type, misc]
    """Lightweight decoder-only transformer for binary classification.

    Causal self-attention ensures each timestep only attends to past/present.
    Used when no pretrained foundation model weights are available.

    Parameters
    ----------
    input_dim : int
        Number of input features per timestep.
    config : FinCastConfig
        Model configuration.
    """

    def __init__(self, input_dim: int, config: FinCastConfig) -> None:
        _check_torch()
        super().__init__()
        self.config = config
        d = config.d_model

        self.input_proj = nn.Linear(input_dim, d)

        # Learnable positional encoding
        self.pos_embed = nn.Parameter(torch.zeros(1, config.lookback, d))
        nn.init.trunc_normal_(self.pos_embed, std=0.02)

        # Decoder layers with causal mask
        decoder_layer = nn.TransformerEncoderLayer(
            d_model=d,
            nhead=config.n_heads,
            dim_feedforward=config.d_ff,
            dropout=config.dropout,
            activation="gelu",
            batch_first=True,
            norm_first=True,  # Pre-LayerNorm
        )
        self.decoder = nn.TransformerEncoder(decoder_layer, num_layers=config.n_layers)

        self.output_head = nn.Sequential(
            nn.LayerNorm(d),
            nn.Linear(d, 1),
            nn.Sigmoid(),
        )

    def _make_causal_mask(self, seq_len: int) -> torch.Tensor:
        """Create causal attention mask (upper triangular = -inf)."""
        mask = torch.triu(
            torch.ones(seq_len, seq_len, device=self.pos_embed.device),
            diagonal=1,
        ).bool()
        return mask

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass.

        Parameters
        ----------
        x : torch.Tensor
            Input features ``(B, L, F)``.

        Returns
        -------
        torch.Tensor
            Probabilities ``(B, 1)``.
        """
        B, L, _ = x.shape
        h = self.input_proj(x)  # (B, L, d_model)

        # Add positional encoding (truncate/pad if L differs from config)
        if L <= self.config.lookback:
            h = h + self.pos_embed[:, :L, :]
        else:
            # Extend if needed (rare)
            h = h + F.pad(self.pos_embed, (0, 0, 0, L - self.config.lookback))

        # Causal attention mask
        causal_mask = self._make_causal_mask(L)

        h = self.decoder(h, mask=causal_mask, is_causal=True)

        # Use last timestep for classification
        out = self.output_head(h[:, -1, :])  # (B, 1)
        return out  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# Public expert interface
# ---------------------------------------------------------------------------


class FinCastExpert(SequenceExpert):
    """FinCast financial foundation model expert for crypto prediction.

    Supports three model sources:

    - ``"local"``: Lightweight decoder-only transformer (default, always works)
    - ``"huggingface"``: Load from HuggingFace hub (requires ``transformers``)
    - ``"checkpoint"``: Load from local checkpoint path

    Implements the standard Sibyl DL expert interface: ``predict_proba``,
    ``predict_single``, ``is_fitted``, ``save``, ``load``.

    Parameters
    ----------
    input_dim : int
        Number of features per timestep.
    config : FinCastConfig or None
        Model configuration.
    """

    def __init__(
        self,
        input_dim: int,
        config: FinCastConfig | None = None,
    ) -> None:
        _check_torch()
        self.config = config or FinCastConfig()
        self.input_dim = input_dim

        self._net: Any = None
        self._device = _get_device()
        self._fitted = False

        self._init_model()

    def _init_model(self) -> None:
        """Initialize model based on config.model_source."""
        source = self.config.model_source

        if source == "huggingface" and self.config.hf_model_name:
            self._load_huggingface()
        elif source == "checkpoint" and self.config.checkpoint_path:
            self._load_checkpoint()
        else:
            # Default: local decoder-only transformer
            self._net = _LocalDecoderTransformer(self.input_dim, self.config)
            logger.info(
                "FinCast using local decoder transformer (d_model=%d, n_layers=%d)",
                self.config.d_model,
                self.config.n_layers,
            )

    def _load_huggingface(self) -> None:
        """Try loading a pretrained model from HuggingFace.

        Falls back to local model if the model/library is unavailable.
        """
        try:
            from transformers import AutoModel

            hf_model = AutoModel.from_pretrained(self.config.hf_model_name)
            logger.info("Loaded HuggingFace model: %s", self.config.hf_model_name)
            # Wrap HF model with an output head for binary classification
            self._net = _HFModelWrapper(hf_model, self.config)
        except Exception as exc:
            logger.warning(
                "Failed to load HuggingFace model '%s': %s. Falling back to local decoder.",
                self.config.hf_model_name,
                exc,
            )
            self._net = _LocalDecoderTransformer(self.input_dim, self.config)

    def _load_checkpoint(self) -> None:
        """Load model from a local checkpoint path.

        Falls back to local model if checkpoint is invalid.
        """
        ckpt_path = Path(self.config.checkpoint_path)
        if not ckpt_path.exists():
            logger.warning(
                "Checkpoint not found at '%s'. Falling back to local decoder.",
                ckpt_path,
            )
            self._net = _LocalDecoderTransformer(self.input_dim, self.config)
            return

        try:
            self._net = _LocalDecoderTransformer(self.input_dim, self.config)
            state_dict = torch.load(ckpt_path, weights_only=True, map_location="cpu")
            self._net.load_state_dict(state_dict)
            logger.info("Loaded checkpoint from %s", ckpt_path)
        except Exception as exc:
            logger.warning(
                "Failed to load checkpoint '%s': %s. "
                "Falling back to freshly initialized local decoder.",
                ckpt_path,
                exc,
            )
            self._net = _LocalDecoderTransformer(self.input_dim, self.config)

    @property
    def is_fitted(self) -> bool:
        """Whether the model has been trained or loaded with weights."""
        return self._fitted

    @property
    def lookback(self) -> int:
        """Number of timesteps per input sequence."""
        return self.config.lookback

    # ---- Training ----------------------------------------------------------

    def fit(self, X: np.ndarray, y: np.ndarray) -> list[float]:
        """Fine-tune on labeled sequences.

        Parameters
        ----------
        X : np.ndarray
            Feature sequences ``(N, L, F)``.
        y : np.ndarray
            Binary labels ``(N,)``.

        Returns
        -------
        list[float]
            Per-epoch training losses.
        """
        _check_torch()
        from torch.utils.data import DataLoader, TensorDataset

        device = self._device
        self._net.to(device)

        X_t = torch.nan_to_num(torch.from_numpy(X.astype(np.float32)), nan=0.0).to(device)
        y_t = torch.from_numpy(y.astype(np.float32)).to(device)

        dataset = TensorDataset(X_t, y_t)
        loader = DataLoader(dataset, batch_size=self.config.batch_size, shuffle=True)

        optimizer = torch.optim.Adam(self._net.parameters(), lr=self.config.lr)
        criterion = nn.BCELoss()

        losses: list[float] = []
        self._net.train()

        for epoch in range(self.config.n_epochs):
            epoch_loss = 0.0
            n_batches = 0

            for xb, yb in loader:
                optimizer.zero_grad()
                pred = self._net(xb)
                loss = criterion(pred.squeeze(-1), yb)
                loss.backward()
                optimizer.step()
                epoch_loss += loss.item()
                n_batches += 1

            avg_loss = epoch_loss / max(n_batches, 1)
            losses.append(avg_loss)

            if (epoch + 1) % 10 == 0:
                logger.info(
                    "FinCast epoch %d/%d: loss=%.4f",
                    epoch + 1,
                    self.config.n_epochs,
                    avg_loss,
                )

        self._fitted = True
        self._net.eval()
        self._net.to("cpu")
        return losses

    # ---- Prediction --------------------------------------------------------

    def predict_proba(self, X_seq: np.ndarray) -> float | np.ndarray:
        """Predict probability from feature sequences.

        Parameters
        ----------
        X_seq : np.ndarray
            Shape ``(batch, lookback, features)`` or ``(lookback, features)``.

        Returns
        -------
        float or np.ndarray
            Scalar for single sample, ``(batch,)`` array for batch.
        """
        _check_torch()
        if not self._fitted:
            raise RuntimeError("FinCastExpert has not been trained. Call fit() first.")

        single = X_seq.ndim == 2
        if single:
            X_seq = X_seq[np.newaxis, ...]

        self._net.eval()
        with torch.no_grad():
            x = torch.nan_to_num(torch.from_numpy(X_seq.astype(np.float32)), nan=0.0)
            probs = self._net(x).squeeze(-1).cpu().numpy()

        return float(probs[0]) if single else probs

    def predict_single(self, X_seq: np.ndarray) -> float:
        """Predict a single probability from ``(lookback, features)`` array."""
        prob = self.predict_proba(X_seq)
        if isinstance(prob, np.ndarray):
            return float(prob.item())
        return float(prob)

    # ---- Persistence -------------------------------------------------------

    def save(self, path: str) -> None:
        """Save model to directory."""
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
            self._net.state_dict(), save_dir / "fincast.pt", meta, save_dir / "config.json"
        )

    @classmethod
    def load(cls, path: str) -> FinCastExpert:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "fincast.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"fincast checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and fincast.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        config = FinCastConfig(
            lookback=meta.get("lookback", 30),
            d_model=meta.get("d_model", 64),
            n_layers=meta.get("n_layers", 4),
            n_heads=meta.get("n_heads", 4),
            d_ff=meta.get("d_ff", 128),
            dropout=meta.get("dropout", 0.1),
            n_epochs=meta.get("n_epochs", 30),
            batch_size=meta.get("batch_size", 32),
            lr=meta.get("lr", 1e-4),
            model_source="local",  # Always load as local on restore
            hf_model_name=meta.get("hf_model_name", ""),
            checkpoint_path="",  # Don't restore from checkpoint path
            use_lora=meta.get("use_lora", False),
            lora_rank=meta.get("lora_rank", 8),
        )
        expert = cls(input_dim=meta["input_dim"], config=config)
        expert._net.load_state_dict(
            torch.load(
                weights_path,
                weights_only=True,
                map_location="cpu",
            ),
        )
        expert._fitted = meta.get("fitted", True)
        return expert


# ---------------------------------------------------------------------------
# HuggingFace model wrapper (placeholder for when weights become available)
# ---------------------------------------------------------------------------


class _HFModelWrapper(_BaseModule):  # type: ignore[valid-type, misc]
    """Wrapper adding a binary classification head to a HuggingFace model.

    This is a structural placeholder. When FinCast or similar foundation
    model weights become publicly available on HuggingFace, this wrapper
    projects the model's hidden states to a probability output.

    Parameters
    ----------
    hf_model : nn.Module
        A HuggingFace model instance.
    config : FinCastConfig
        Configuration for the output head.
    """

    def __init__(self, hf_model: Any, config: FinCastConfig) -> None:
        _check_torch()
        super().__init__()
        self.hf_model = hf_model

        # Infer hidden size from the HF model config
        hidden_size = getattr(getattr(hf_model, "config", None), "hidden_size", config.d_model)

        self.output_head = nn.Sequential(
            nn.LayerNorm(hidden_size),
            nn.Linear(hidden_size, 1),
            nn.Sigmoid(),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass through HF model + classification head.

        Parameters
        ----------
        x : torch.Tensor
            Input features ``(B, L, F)``.

        Returns
        -------
        torch.Tensor
            Probabilities ``(B, 1)``.
        """
        # HF models typically expect input_ids; for time series we pass
        # through the model's forward and extract last hidden state
        try:
            outputs = self.hf_model(inputs_embeds=x)
            if hasattr(outputs, "last_hidden_state"):
                hidden = outputs.last_hidden_state[:, -1, :]
            else:
                hidden = outputs[0][:, -1, :]
        except Exception:
            # Fallback: just use input projection
            hidden = x[:, -1, :]

        return self.output_head(hidden)  # type: ignore[no-any-return]
