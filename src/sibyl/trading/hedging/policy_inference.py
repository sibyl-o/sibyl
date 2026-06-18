"""Activation-aware NumPy inference over the deep-hedger JSON weights artifact.

This is the Python twin of OCaml ``Nn_inference`` (``ocaml/lib/nn/nn_inference.ml``).
It loads the same ``hedge_weights.json`` the OCaml ``Deep_hedger`` strategy
consumes and runs the identical forward pass — ReLU on hidden layers, **tanh on
the terminal layer** — so a position emitted on the Python futures host matches
what OCaml would emit for the same features.

This parity is no longer asserted only in prose: per ADR-007,
``tests/unit/trading/hedging/test_nn_ocaml_parity.py`` runs the *actual* OCaml
engine (via ``sibyl.ocaml.kernel``) over the shared golden-vector file
``tests/shared_test_vectors/nn_reference.json`` and asserts byte-precision
agreement, with OCaml- and Python-side golden tests guarding each implementation
independently. This twin stays the per-tick hot path until the persistent
``serve`` daemon (ADR-007 A2) makes calling OCaml cheap enough.

Do **not** reuse ``scripts/train_deep_hedger.py:nn_forward`` for position
scaling: that helper hard-codes an *identity* terminal (the SBDH binary
convention) and would skip the tanh that squashes the policy output into
``[-1, 1]`` before it is scaled to lots/contracts.

Weights schema (matches ``Nn_inference.load``)::

    {"layers": [{"weights": [[...]], "biases": [...], "activation": "relu"}, ...]}
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

_ACTIVATIONS = {"relu", "tanh", "linear"}


@dataclass(frozen=True)
class _Layer:
    weights: np.ndarray  # (out_dim, in_dim) float64
    biases: np.ndarray  # (out_dim,) float64
    activation: str


@dataclass(frozen=True)
class HedgePolicyNet:
    """A feed-forward hedge policy loaded from the JSON weights artifact."""

    layers: tuple[_Layer, ...]
    input_dim: int
    output_dim: int

    def forward(self, x: np.ndarray) -> np.ndarray:
        """Run the full forward pass. ``x`` is ``(input_dim,)``."""
        if x.shape[-1] != self.input_dim:
            raise ValueError(f"policy expected {self.input_dim} inputs, got {x.shape[-1]}")
        out = np.asarray(x, dtype=np.float64)
        for layer in self.layers:
            out = layer.weights @ out + layer.biases
            out = _apply(layer.activation, out)
        return out

    def forward_scalar(self, x: np.ndarray) -> float:
        """Forward pass for a single-output network → scalar in ``[-1, 1]``."""
        out = self.forward(x)
        if out.shape[0] != 1:
            raise ValueError(f"forward_scalar: expected 1 output, got {out.shape[0]}")
        return float(out[0])

    def forward_batch(self, x: np.ndarray) -> np.ndarray:
        """Vectorized forward over a ``(batch, input_dim)`` matrix → ``(batch, out)``."""
        x = np.asarray(x, dtype=np.float64)
        if x.ndim != 2 or x.shape[1] != self.input_dim:
            raise ValueError(f"forward_batch expected (batch, {self.input_dim}), got {x.shape}")
        out = x
        for layer in self.layers:
            out = out @ layer.weights.T + layer.biases
            out = _apply(layer.activation, out)
        return out


@dataclass(frozen=True)
class Normalizer:
    """Z-score normalizer: ``(x - mean) / max(std, 1e-8)``."""

    means: np.ndarray
    stds: np.ndarray

    def normalize(self, x: np.ndarray) -> np.ndarray:
        result: np.ndarray = (np.asarray(x, dtype=np.float64) - self.means) / np.maximum(
            self.stds, 1e-8
        )
        return result


def _apply(activation: str, x: np.ndarray) -> np.ndarray:
    result: np.ndarray
    if activation == "relu":
        result = np.maximum(x, 0.0)
    elif activation == "tanh":
        result = np.tanh(x)
    else:  # linear
        result = x
    return result


def load_policy(path: str | Path) -> HedgePolicyNet:
    """Load a :class:`HedgePolicyNet` from ``hedge_weights.json``."""
    blob = json.loads(Path(path).read_text())
    layers_json = blob.get("layers")
    if not isinstance(layers_json, list) or not layers_json:
        raise ValueError(f"weights file {path} has no layers")

    layers: list[_Layer] = []
    for i, lj in enumerate(layers_json):
        act = lj.get("activation", "linear")
        if act not in _ACTIVATIONS:
            raise ValueError(f"layer {i}: unknown activation {act!r}")
        w = np.asarray(lj["weights"], dtype=np.float64)
        b = np.asarray(lj["biases"], dtype=np.float64)
        if w.ndim != 2 or b.ndim != 1 or w.shape[0] != b.shape[0]:
            raise ValueError(f"layer {i}: weights {w.shape} / biases {b.shape} mismatch")
        layers.append(_Layer(weights=w, biases=b, activation=act))

    # Validate the dimension chain.
    for a, nxt in zip(layers, layers[1:]):
        if a.weights.shape[0] != nxt.weights.shape[1]:
            raise ValueError(
                f"dim mismatch: layer out={a.weights.shape[0]}, next in={nxt.weights.shape[1]}"
            )
    return HedgePolicyNet(
        layers=tuple(layers),
        input_dim=layers[0].weights.shape[1],
        output_dim=layers[-1].weights.shape[0],
    )


def load_normalizer(path: str | Path) -> Normalizer:
    """Load a :class:`Normalizer` from ``hedge_normalizer.json``."""
    blob = json.loads(Path(path).read_text())
    means = np.asarray(blob["means"], dtype=np.float64)
    stds = np.asarray(blob["stds"], dtype=np.float64)
    if means.shape != stds.shape:
        raise ValueError("normalizer means/stds length mismatch")
    return Normalizer(means=means, stds=stds)


def validate_normalizer_dim(normalizer: Normalizer, policy: HedgePolicyNet) -> None:
    """Raise ``ValueError`` if the normalizer's feature count != ``policy.input_dim``.

    A normalizer trained on a different feature set / window than the policy would
    otherwise surface late as a cryptic NumPy broadcast error mid-forward (Python),
    or — on the OCaml ``Deep_hedger`` path — silently misalign normalization and
    feed the net garbage. Validated at load so callers can fail closed to the
    analytical baseline rather than hedge on misnormalized features.
    """
    n = int(normalizer.means.shape[0]) if normalizer.means.ndim == 1 else -1
    if n != policy.input_dim:
        raise ValueError(
            f"normalizer feature count {n} != policy input_dim {policy.input_dim}"
        )


__all__ = [
    "HedgePolicyNet",
    "Normalizer",
    "load_normalizer",
    "load_policy",
    "validate_normalizer_dim",
]
