"""Runtime Rough Heston parity: OCaml kernel (`price.rough_heston`).

Rough Heston has NO Python twin, so this validates two ways (ADR-009):
1. **Regression** — the kernel reproduces the frozen `rough_heston_reference.json`
   to 1e-9 (at the default n_steps=200).
2. **Correctness anchor**: as the Hurst exponent h→0.5 the model approaches
   classical Heston — checked at h=0.49 to the Adams fractional-ODE discretization
   tolerance (~3e-2; the gap shrinks with n_steps and as h→0.5). Plus put-call
   parity (exact).

Skips when the OCaml binary is absent.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from sibyl.ocaml import kernel

_GOLDEN = json.loads(
    (Path(__file__).parents[3] / "shared_test_vectors" / "rough_heston_reference.json").read_text()
)


@pytest.fixture(scope="module")
def dx():
    try:
        k = kernel.DxKernel()
        k.ping()
    except (kernel.OCamlKernelUnavailable, kernel.KernelError):
        pytest.skip("sibyl-dx binary unavailable (cd ocaml && dune build)")
    try:
        yield k
    finally:
        k.close()


@pytest.mark.parametrize(
    "vec", _GOLDEN["vectors"], ids=lambda v: f"K{v['inputs']['strike']}_h{v['inputs']['h']}"
)
def test_rough_heston_matches_frozen_golden(dx, vec) -> None:
    price = dx.request("price.rough_heston", vec["inputs"])["price"]
    assert price == pytest.approx(
        vec["expected"]["price"], abs=_GOLDEN["tolerances"]["price"], rel=0.0
    )


def test_h_near_half_approaches_heston(dx) -> None:
    """h→0.5 recovers classical Heston (to the Adams discretization tolerance)."""
    base = {
        "spot": 100,
        "strike": 105,
        "v0": 0.04,
        "kappa": 1.5,
        "theta": 0.04,
        "sigma": 0.30,
        "rho": -0.6,
        "tte_days": 90,
        "rate": 0.05,
    }
    rough = dx.request("price.rough_heston", {**base, "h": 0.49})["price"]
    heston = dx.request("price.heston", base)["price"]
    assert rough == pytest.approx(heston, abs=5e-2)


def test_put_call_parity(dx) -> None:
    base = {
        "spot": 100,
        "strike": 105,
        "v0": 0.04,
        "kappa": 1.5,
        "theta": 0.04,
        "sigma": 0.30,
        "rho": -0.6,
        "h": 0.10,
        "tte_days": 90,
        "rate": 0.05,
    }
    c = dx.request("price.rough_heston", {**base, "is_put": False})["price"]
    p = dx.request("price.rough_heston", {**base, "is_put": True})["price"]
    rhs = 100 - 105 * math.exp(-0.05 * 90 / 365)
    assert (c - p) == pytest.approx(rhs, abs=1e-9)
