"""Shared BS reference vectors — Python side.

These tests run every Python BS vector. The matching OCaml test is in
ocaml/test/test_bs_vectors.ml. If either side drifts, one test breaks.

To regenerate vectors: edit tests/shared_test_vectors/bs_reference.json and
update both sides. The tolerances are deliberately tight (1e-4 for price,
1e-5 for delta/gamma/vega) so small algorithmic changes surface immediately.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.pricing.bs import bs_greeks

VECTORS_PATH = Path(__file__).parent.parent.parent / "shared_test_vectors" / "bs_reference.json"


def load_vectors() -> dict:
    return json.loads(VECTORS_PATH.read_text())


@pytest.fixture(scope="module")
def spec() -> dict:
    return load_vectors()


@pytest.mark.parametrize(
    "vector_id",
    [
        "atm_call_30d",
        "atm_put_30d",
        "otm_call_90d",
        "itm_put_60d",
        "deep_itm_call",
        "deep_otm_put",
        "short_tenor_atm",
        "long_tenor_atm",
        "zero_rate",
        "high_vol",
    ],
)
def test_reference_vector(spec: dict, vector_id: str) -> None:
    """Each reference vector must produce the expected outputs within tolerance."""
    vec = next(v for v in spec["vectors"] if v["id"] == vector_id)
    tol = spec["tolerances"]

    inp = vec["inputs"]
    exp = vec["expected"]

    g = bs_greeks(**inp)

    # Price
    assert abs(g.price - exp["price"]) < tol["price"], (
        f"{vector_id} price: expected {exp['price']}, got {g.price}"
    )
    # Delta
    assert abs(g.delta - exp["delta"]) < tol["delta"], (
        f"{vector_id} delta: expected {exp['delta']}, got {g.delta}"
    )
    # Gamma
    assert abs(g.gamma - exp["gamma"]) < tol["gamma"], (
        f"{vector_id} gamma: expected {exp['gamma']}, got {g.gamma}"
    )
    # Theta
    assert abs(g.theta - exp["theta"]) < tol["theta"], (
        f"{vector_id} theta: expected {exp['theta']}, got {g.theta}"
    )
    # Vega
    assert abs(g.vega - exp["vega"]) < tol["vega"], (
        f"{vector_id} vega: expected {exp['vega']}, got {g.vega}"
    )
    # Rho
    assert abs(g.rho - exp["rho"]) < tol["rho"], (
        f"{vector_id} rho: expected {exp['rho']}, got {g.rho}"
    )
