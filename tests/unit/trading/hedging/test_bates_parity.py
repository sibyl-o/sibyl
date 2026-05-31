"""Runtime Bates parity: OCaml kernel (`price.bates`).

Bates has NO Python twin, so this validates two ways (ADR-009):
1. **Regression** — the kernel reproduces the frozen `bates_reference.json` to 1e-9.
2. **Correctness anchors** (closed-form limits): the jump intensity λ→0 collapses
   Bates to Heston *exactly* (the jump characteristic function becomes 1), and
   put-call parity C−P = S−K·e^{−rT} holds exactly.

Skips when the OCaml binary is absent.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from sibyl.ocaml import kernel

_GOLDEN = json.loads(
    (Path(__file__).parents[3] / "shared_test_vectors" / "bates_reference.json").read_text()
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


@pytest.mark.parametrize("vec", _GOLDEN["vectors"], ids=lambda v: f"K{v['inputs']['strike']}")
def test_bates_matches_frozen_golden(dx, vec) -> None:
    price = dx.request("price.bates", vec["inputs"])["price"]
    assert price == pytest.approx(
        vec["expected"]["price"], abs=_GOLDEN["tolerances"]["price"], rel=0.0
    )


def test_intensity_zero_recovers_heston(dx) -> None:
    """λ=0 makes the jump CF identically 1, so Bates ≡ Heston (exact)."""
    heston_p = {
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
    bates = dx.request(
        "price.bates", {**heston_p, "intensity": 0.0, "jump_mean": -0.10, "jump_vol": 0.15}
    )["price"]
    heston = dx.request("price.heston", heston_p)["price"]
    assert bates == pytest.approx(heston, abs=1e-9, rel=0.0)


def test_put_call_parity(dx) -> None:
    base = {
        "spot": 100,
        "strike": 105,
        "v0": 0.04,
        "kappa": 1.5,
        "theta": 0.04,
        "sigma": 0.30,
        "rho": -0.6,
        "intensity": 0.5,
        "jump_mean": -0.10,
        "jump_vol": 0.15,
        "tte_days": 90,
        "rate": 0.05,
    }
    c = dx.request("price.bates", {**base, "is_put": False})["price"]
    p = dx.request("price.bates", {**base, "is_put": True})["price"]
    rhs = 100 - 105 * math.exp(-0.05 * 90 / 365)
    assert (c - p) == pytest.approx(rhs, abs=1e-9)


def test_jumps_raise_price(dx) -> None:
    """A non-zero crash-jump intensity adds left-tail mass → richer options."""
    base = {
        "spot": 100,
        "strike": 100,
        "v0": 0.04,
        "kappa": 1.5,
        "theta": 0.04,
        "sigma": 0.30,
        "rho": -0.6,
        "jump_mean": -0.10,
        "jump_vol": 0.15,
        "tte_days": 90,
        "rate": 0.05,
    }
    no_jump = dx.request("price.bates", {**base, "intensity": 0.0})["price"]
    with_jump = dx.request("price.bates", {**base, "intensity": 1.5})["price"]
    assert with_jump > no_jump
