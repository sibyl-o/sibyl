"""Runtime Heston parity: OCaml kernel (`price.heston` / `iv.heston`).

Heston has NO Python twin, so this validates two ways (ADR-009):
1. **Regression** — the kernel reproduces the frozen `heston_reference.json`
   (the OCaml-self golden) to 1e-9.
2. **Correctness anchors** (closed-form limits that catch a wrong baseline):
   - vol-of-vol σ→0 with v0=θ=vol² collapses to Black-Scholes (to the
     Gauss-Laguerre quadrature accuracy, ~3e-3);
   - put-call parity C−P = S−K·e^{−rT} (exact, built into the price formula).

Skips when the OCaml binary is absent.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from sibyl.ocaml import kernel
from sibyl.pricing.bs import bs_price

_GOLDEN = json.loads(
    (Path(__file__).parents[3] / "shared_test_vectors" / "heston_reference.json").read_text()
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


@pytest.mark.parametrize("vec", _GOLDEN["vectors"], ids=lambda v: f"K={v['inputs']['strike']}")
def test_heston_matches_frozen_golden(dx, vec) -> None:
    inp, exp = vec["inputs"], vec["expected"]
    tol = _GOLDEN["tolerances"]
    price = dx.request("price.heston", inp)["price"]
    assert price == pytest.approx(exp["price"], abs=tol["price"], rel=0.0)
    iv_params = {k: v for k, v in inp.items() if k != "is_put"}
    iv = dx.request("iv.heston", iv_params)["iv"]
    assert iv == pytest.approx(exp["iv"], abs=tol["iv"], rel=0.0)


def test_sigma_to_zero_recovers_bs(dx) -> None:
    """vol-of-vol → 0 with v0 = θ = vol² is a deterministic-vol model = BS(vol).
    Agreement is bounded by the 32-node Gauss-Laguerre quadrature (~3e-3)."""
    vol = 0.20
    p = {
        "spot": 100,
        "strike": 105,
        "v0": vol * vol,
        "kappa": 1.0,
        "theta": vol * vol,
        "sigma": 1e-4,
        "rho": 0.0,
        "tte_days": 90,
        "rate": 0.05,
    }
    hp = dx.request("price.heston", p)["price"]
    bsp = bs_price(100, 105, 90 / 365, vol, 0.05, "call")
    assert hp == pytest.approx(bsp, abs=5e-3)


def test_put_call_parity(dx) -> None:
    base = {
        "spot": 100,
        "strike": 105,
        "v0": 0.04,
        "kappa": 1.5,
        "theta": 0.04,
        "sigma": 0.30,
        "rho": -0.60,
        "tte_days": 90,
        "rate": 0.05,
    }
    c = dx.request("price.heston", {**base, "is_put": False})["price"]
    p = dx.request("price.heston", {**base, "is_put": True})["price"]
    rhs = 100 - 105 * math.exp(-0.05 * 90 / 365)
    assert (c - p) == pytest.approx(rhs, abs=1e-9)


def test_perturbing_one_side_breaks_parity(dx) -> None:
    """ADR-009 acceptance: nudging a golden expected past tolerance must fail."""
    vec = _GOLDEN["vectors"][0]
    price = dx.request("price.heston", vec["inputs"])["price"]
    assert price != pytest.approx(vec["expected"]["price"] + 1.0, abs=1e-9, rel=0.0)
