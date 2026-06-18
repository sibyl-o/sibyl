"""Tests for the activation-aware NumPy policy inference (OCaml parity)."""

from __future__ import annotations

import json

import numpy as np
import pytest

from sibyl.trading.hedging.policy_inference import (
    load_normalizer,
    load_policy,
    validate_normalizer_dim,
)

# A 2 → 3 → 1 net: ReLU hidden, tanh terminal (the HedgePolicy convention).
_NET = {
    "layers": [
        {
            "weights": [[1.0, -2.0], [0.5, 0.5], [-1.0, 0.0]],
            "biases": [0.1, -0.2, 0.3],
            "activation": "relu",
        },
        {
            "weights": [[0.7, -0.4, 1.2]],
            "biases": [0.05],
            "activation": "tanh",
        },
    ]
}


def _reference_forward(x: np.ndarray) -> float:
    """Independent reference: relu hidden, tanh terminal."""
    w1 = np.array(_NET["layers"][0]["weights"])
    b1 = np.array(_NET["layers"][0]["biases"])
    w2 = np.array(_NET["layers"][1]["weights"])
    b2 = np.array(_NET["layers"][1]["biases"])
    h = np.maximum(w1 @ x + b1, 0.0)
    return float(np.tanh(w2 @ h + b2)[0])


def _write_net(tmp_path):
    path = tmp_path / "hedge_weights.json"
    path.write_text(json.dumps(_NET))
    return path


def test_forward_matches_reference(tmp_path) -> None:
    policy = load_policy(_write_net(tmp_path))
    for x in ([0.5, -0.3], [2.0, 1.0], [-1.0, -1.0]):
        xa = np.array(x)
        assert policy.forward_scalar(xa) == pytest.approx(_reference_forward(xa), rel=1e-12)


def test_terminal_is_tanh_bounded(tmp_path) -> None:
    policy = load_policy(_write_net(tmp_path))
    # Large inputs saturate tanh to ±1.0 (bounded) — an identity terminal would
    # return ~1e6 here. This is the key OCaml-parity property the host relies on.
    out = policy.forward_scalar(np.array([1e6, 1e6]))
    assert -1.0 <= out <= 1.0
    assert abs(out) == 1.0  # saturated, not unbounded


def test_forward_batch_matches_scalar(tmp_path) -> None:
    policy = load_policy(_write_net(tmp_path))
    batch = np.array([[0.5, -0.3], [2.0, 1.0], [-1.0, -1.0]])
    batched = policy.forward_batch(batch)[:, 0]
    for i in range(batch.shape[0]):
        assert batched[i] == pytest.approx(policy.forward_scalar(batch[i]), rel=1e-12)


def test_input_dim_validation(tmp_path) -> None:
    policy = load_policy(_write_net(tmp_path))
    assert policy.input_dim == 2
    assert policy.output_dim == 1
    with pytest.raises(ValueError):
        policy.forward(np.array([1.0, 2.0, 3.0]))


def test_dim_chain_mismatch_rejected(tmp_path) -> None:
    bad = {
        "layers": [
            {"weights": [[1.0, 2.0]], "biases": [0.0], "activation": "relu"},
            {"weights": [[1.0, 2.0]], "biases": [0.0], "activation": "tanh"},
        ]
    }
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad))
    with pytest.raises(ValueError):
        load_policy(path)


def test_validate_normalizer_dim_matches(tmp_path) -> None:
    policy = load_policy(_write_net(tmp_path))  # input_dim == 2
    norm_path = tmp_path / "norm.json"
    norm_path.write_text(json.dumps({"means": [1.0, 2.0], "stds": [2.0, 1.0]}))
    # 2 features vs input_dim 2 → no raise.
    validate_normalizer_dim(load_normalizer(norm_path), policy)


def test_validate_normalizer_dim_mismatch_raises(tmp_path) -> None:
    policy = load_policy(_write_net(tmp_path))  # input_dim == 2
    norm_path = tmp_path / "norm.json"
    norm_path.write_text(json.dumps({"means": [1.0, 2.0, 3.0], "stds": [2.0, 1.0, 1.0]}))
    # 3 features vs input_dim 2 → mismatch caught at load, not as a broadcast error.
    with pytest.raises(ValueError, match="input_dim"):
        validate_normalizer_dim(load_normalizer(norm_path), policy)


def test_normalizer_zscore(tmp_path) -> None:
    path = tmp_path / "norm.json"
    path.write_text(json.dumps({"means": [1.0, 2.0], "stds": [2.0, 0.0]}))
    norm = load_normalizer(path)
    out = norm.normalize(np.array([3.0, 2.0]))
    # (3-1)/2 = 1.0; (2-2)/max(0,1e-8) = 0.0 (division-by-zero guard).
    assert out[0] == pytest.approx(1.0)
    assert out[1] == pytest.approx(0.0)
