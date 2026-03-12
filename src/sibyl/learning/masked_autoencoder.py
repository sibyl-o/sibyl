"""Masked Autoencoder for self-supervised pretraining on time series.

Masks random time steps from feature sequences and trains an
encoder-decoder to reconstruct the masked positions.  The encoder
learns temporal representations without labels.

Architecture:
    Input: (batch, lookback, n_features)
    Mask:  randomly zero out mask_ratio% of time steps
    Encoder: Transformer encoder (patch embedding + positional encoding)
    Decoder: Linear(d_model, n_features) → reconstruct masked positions
    Loss: MSE on masked positions only

References:
    He, K. et al. (2022). "Masked Autoencoders Are Scalable Vision
    Learners." CVPR 2022. Adapted for 1D time series.

Usage::

    from sibyl.learning.masked_autoencoder import MaskedAutoencoderNetwork

    mae = MaskedAutoencoderNetwork(n_features=31, lookback=30)
    loss = mae.forward_pretrain(x_batch, mask_ratio=0.4)
"""

from __future__ import annotations

import logging
import math

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object

logger = logging.getLogger(__name__)


def _check_torch() -> None:
    if torch is None:
        raise ImportError("MaskedAutoencoder requires PyTorch. Install with: pip install torch")


class MaskedAutoencoderNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Transformer-based Masked Autoencoder for time series pretraining.

    The encoder architecture matches PatchTST (patch embedding +
    transformer encoder) so that pretrained weights can be transferred
    directly to the PatchTST expert.

    Parameters:
        n_features: Number of input features per time step.
        lookback: Sequence length (time steps).
        patch_size: Size of each patch (time steps grouped together).
        d_model: Transformer hidden dimension.
        n_heads: Number of attention heads.
        n_layers: Number of transformer encoder layers.
        d_ff: Feed-forward dimension in transformer.
        dropout: Dropout rate.
    """

    def __init__(
        self,
        n_features: int,
        lookback: int = 30,
        patch_size: int = 6,
        d_model: int = 32,
        n_heads: int = 4,
        n_layers: int = 3,
        d_ff: int = 64,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        super().__init__()

        self.n_features = n_features
        self.lookback = lookback
        self.patch_size = patch_size
        self.d_model = d_model

        # Match PatchTST patch layout
        self.n_patches = math.ceil(lookback / patch_size)
        self.padded_len = self.n_patches * patch_size

        # Encoder (matches PatchTST architecture)
        self.patch_embed = nn.Linear(patch_size, d_model)
        self.pos_embed = nn.Parameter(torch.zeros(1, self.n_patches, d_model))
        nn.init.trunc_normal_(self.pos_embed, std=0.02)

        encoder_layer = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=n_heads,
            dim_feedforward=d_ff,
            dropout=dropout,
            batch_first=True,
            activation="gelu",
        )
        self.encoder = nn.TransformerEncoder(
            encoder_layer,
            num_layers=n_layers,
        )

        # Decoder: project back to feature space for reconstruction
        # Operates on per-channel encoded patches
        self.decoder = nn.Sequential(
            nn.Linear(d_model, d_ff),
            nn.GELU(),
            nn.Linear(d_ff, patch_size),
        )

        # Mask token: learnable embedding for masked patches
        self.mask_token = nn.Parameter(torch.zeros(1, 1, d_model))
        nn.init.normal_(self.mask_token, std=0.02)

    def forward_pretrain(
        self,
        x: torch.Tensor,
        mask_ratio: float = 0.4,
    ) -> torch.Tensor:
        """Forward pass for pretraining: mask, encode, decode, compute loss.

        Args:
            x: Input tensor of shape (B, L, F).
            mask_ratio: Fraction of patches to mask (0 to 1).

        Returns:
            MSE loss on masked positions (scalar tensor).
        """
        B, L, F = x.shape

        # Pad if needed
        if L < self.padded_len:
            x = torch.nn.functional.pad(x, (0, 0, 0, self.padded_len - L))

        # Process each channel independently (channel-independent like PatchTST)
        # (B, padded_len, F) -> (B, F, padded_len)
        x_ch = x.transpose(1, 2)

        # Reshape to patches: (B*F, n_patches, patch_size)
        x_patches = x_ch.reshape(B * F, self.n_patches, self.patch_size)

        # Generate mask: randomly select patches to mask
        n_mask = max(1, int(self.n_patches * mask_ratio))
        # (B*F, n_patches) boolean mask — True = masked
        mask = torch.zeros(B * F, self.n_patches, dtype=torch.bool, device=x.device)
        for i in range(B * F):
            idx = torch.randperm(self.n_patches, device=x.device)[:n_mask]
            mask[i, idx] = True

        # Embed patches
        embedded = self.patch_embed(x_patches) + self.pos_embed  # (B*F, n_patches, d_model)

        # Replace masked patches with mask token
        mask_expanded = mask.unsqueeze(-1).expand_as(embedded)
        embedded = torch.where(mask_expanded, self.mask_token.expand_as(embedded), embedded)

        # Encode
        encoded = self.encoder(embedded)  # (B*F, n_patches, d_model)

        # Decode masked positions only
        decoded = self.decoder(encoded)  # (B*F, n_patches, patch_size)

        # Compute MSE loss on masked patches only
        loss = torch.nn.functional.mse_loss(
            decoded[mask],
            x_patches[mask],
            reduction="mean",
        )

        return loss

    def get_encoder_state_dict(self) -> dict:
        """Extract encoder weights for transfer to PatchTST.

        Returns state dict containing: patch_embed, pos_embed, encoder.
        """
        state = {}
        for name, param in self.named_parameters():
            if name.startswith(("patch_embed", "pos_embed", "encoder")):
                state[name] = param.data.clone()
        # Also include buffers (e.g. layer norm running stats)
        for name, buf in self.named_buffers():
            if name.startswith(("patch_embed", "pos_embed", "encoder")):
                state[name] = buf.clone()
        return state
