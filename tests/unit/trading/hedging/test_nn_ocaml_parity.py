"""Cross-language NN parity: OCaml ``sibyl-dx nn-forward`` vs the NumPy twin.

This is the teeth behind ``policy_inference``'s long-standing claim that its
forward pass matches OCaml ``Nn_inference`` — a claim that was previously only
asserted in prose and checked Python-against-Python. Here the *actual* compiled
OCaml engine is the oracle.

Skips when the compiled binary is absent (opam-less CI shards), so the Python
suite stays green; the OCaml half of the contract is enforced by
``cd ocaml && dune build && dune test`` (``ocaml/test/test_nn_vectors.ml``).

Run locally after ``cd ocaml && dune build``::

    uv run pytest tests/unit/trading/hedging/test_nn_ocaml_parity.py -o "addopts=" -q
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from sibyl.ocaml import kernel
from sibyl.trading.hedging.policy_inference import load_policy

VECTORS_PATH = Path(__file__).resolve().parents[3] / "shared_test_vectors" / "nn_reference.json"
_SPEC = json.loads(VECTORS_PATH.read_text())


@pytest.fixture(scope="module")
def _require_ocaml() -> None:
    try:
        kernel.ocaml_binary_path()
    except kernel.OCamlKernelUnavailable:
        pytest.skip(
            "sibyl-dx binary not built (cd ocaml && dune build) — "
            "cross-language parity is enforced on the OCaml side by dune test"
        )


def test_nn_forward_matches_numpy_twin(_require_ocaml, tmp_path) -> None:
    """The OCaml engine and the Python NumPy twin must agree to float precision."""
    net = _SPEC["net"]
    inputs = [v["input"] for v in _SPEC["vectors"]]

    # Oracle: the production OCaml engine, one spawn for the whole batch.
    ocaml_out = kernel.nn_forward(net, inputs)

    # Twin: the NumPy reimplementation, via the production loader.
    net_path = tmp_path / "net.json"
    net_path.write_text(json.dumps(net))
    policy = load_policy(net_path)

    assert len(ocaml_out) == len(inputs)
    for i, x in enumerate(inputs):
        twin = float(policy.forward(np.array(x, dtype=np.float64))[0])
        oc = float(ocaml_out[i][0])
        assert oc == pytest.approx(twin, rel=1e-12, abs=1e-15), (
            f"vector {i} input={x}: OCaml {oc!r} != NumPy twin {twin!r}"
        )


def test_perturbing_twin_breaks_parity(_require_ocaml, tmp_path) -> None:
    """Sanity check that the parity assertion has teeth: a perturbed net diverges."""
    net = _SPEC["net"]
    # Flip the sign of one terminal weight in the Python-loaded net only.
    perturbed = json.loads(json.dumps(net))
    perturbed["layers"][-1]["weights"][0][0] *= -1.0
    net_path = tmp_path / "perturbed.json"
    net_path.write_text(json.dumps(perturbed))
    policy = load_policy(net_path)

    inputs = [v["input"] for v in _SPEC["vectors"]]
    ocaml_out = kernel.nn_forward(net, inputs)  # unperturbed oracle

    diverged = any(
        abs(float(ocaml_out[i][0]) - float(policy.forward(np.array(x, dtype=np.float64))[0])) > 1e-9
        for i, x in enumerate(inputs)
    )
    assert diverged, "perturbing a terminal weight should break OCaml<->twin parity"
