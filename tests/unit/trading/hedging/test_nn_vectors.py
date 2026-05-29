"""Shared NN forward-pass reference vectors — Python side.

Mirrors ``ocaml/test/test_nn_vectors.ml``: both read
``tests/shared_test_vectors/nn_reference.json``. If the Python NumPy twin
(``policy_inference``) drifts from the OCaml engine, this test or its OCaml
mirror breaks. Never "fix" a failure by loosening the tolerance — regenerate the
vectors (``tests/shared_test_vectors/generate.py``) and update both sides.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from sibyl.trading.hedging.policy_inference import load_policy

VECTORS_PATH = Path(__file__).resolve().parents[3] / "shared_test_vectors" / "nn_reference.json"

_SPEC = json.loads(VECTORS_PATH.read_text())
_IDS = [v["id"] for v in _SPEC["vectors"]]


@pytest.fixture(scope="module")
def spec() -> dict:
    return _SPEC


@pytest.fixture(scope="module")
def policy(tmp_path_factory):
    # Reuse the production loader: dump the embedded net and load_policy it.
    net_path = tmp_path_factory.mktemp("nn") / "net.json"
    net_path.write_text(json.dumps(_SPEC["net"]))
    return load_policy(net_path)


@pytest.mark.parametrize("vector_id", _IDS)
def test_reference_vector(spec: dict, policy, vector_id: str) -> None:
    """Each reference vector must reproduce the recorded output within tolerance."""
    tol = spec["tolerances"]["output"]
    vec = next(v for v in spec["vectors"] if v["id"] == vector_id)

    out = policy.forward(np.array(vec["input"], dtype=np.float64))
    exp = vec["expected"]

    assert len(out) == len(exp), f"{vector_id}: output length {len(out)} != {len(exp)}"
    for i, e in enumerate(exp):
        assert abs(float(out[i]) - e) <= tol, (
            f"{vector_id}[{i}]: expected {e}, got {float(out[i])} (tol {tol})"
        )
