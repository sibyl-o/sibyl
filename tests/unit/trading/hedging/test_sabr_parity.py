"""Runtime SABR parity: OCaml kernel (`iv.sabr` / `price.sabr`), Hagan β=1.

SABR has NO Python twin, so this validates two ways (ADR-009):
1. **Regression** — the kernel reproduces the frozen `sabr_reference.json` to
   1e-9. This is the pin that would have caught the √(FK)-in-z bug fixed in this
   increment (the old qualitative tests never checked an absolute IV).
2. **Correctness anchors** (closed-form limits):
   - ν→0 collapses to a flat smile at α (exact);
   - ATM IV ≈ α;
   - a sanity band proving the OTM smile is *not* exploded (the bug signature).

Skips when the OCaml binary is absent.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.ocaml import kernel

_GOLDEN = json.loads(
    (Path(__file__).parents[3] / "shared_test_vectors" / "sabr_reference.json").read_text()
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
def test_sabr_iv_matches_frozen_golden(dx, vec) -> None:
    iv = dx.request("iv.sabr", vec["inputs"])["iv"]
    assert iv == pytest.approx(vec["expected"]["iv"], abs=_GOLDEN["tolerances"]["iv"], rel=0.0)


def test_nu_zero_is_flat_alpha(dx) -> None:
    """ν→0 kills the smile → IV ≡ α at every strike (exact, no approximation)."""
    for strike in (80, 100, 120):
        iv = dx.request(
            "iv.sabr",
            {
                "alpha": 0.30,
                "rho": 0.0,
                "nu": 0.0,
                "forward": 100,
                "strike": strike,
                "tte_days": 365,
            },
        )["iv"]
        assert iv == pytest.approx(0.30, abs=1e-12, rel=0.0)


def test_atm_near_alpha(dx) -> None:
    iv = dx.request(
        "iv.sabr",
        {"alpha": 0.20, "rho": -0.3, "nu": 0.40, "forward": 100, "strike": 100, "tte_days": 90},
    )["iv"]
    assert iv == pytest.approx(0.20, abs=1e-2)


def test_otm_smile_is_not_exploded(dx) -> None:
    """Regression for the √(FK)-in-z bug: a 10%-OTM IV must be a sane perturbation
    of α (~0.196), NOT ~5× (the bug produced 0.99 here)."""
    iv = dx.request(
        "iv.sabr",
        {"alpha": 0.20, "rho": -0.3, "nu": 0.40, "forward": 100, "strike": 110, "tte_days": 90},
    )["iv"]
    assert 0.15 < iv < 0.25


def test_price_matches_bs_at_its_own_iv(dx) -> None:
    """price.sabr is BS at the SABR IV — cross-check it against price.bs fed the
    kernel's own iv.sabr (forward = spot·e^{rT})."""
    import math

    params = {"alpha": 0.25, "rho": -0.2, "nu": 0.30}
    spot, strike, tte_days, rate = 100, 100, 90, 0.05
    fwd = spot * math.exp(rate * tte_days / 365)
    iv = dx.request("iv.sabr", {**params, "forward": fwd, "strike": strike, "tte_days": tte_days})[
        "iv"
    ]
    sabr_px = dx.request(
        "price.sabr", {**params, "spot": spot, "strike": strike, "tte_days": tte_days, "rate": rate}
    )["price"]
    bs_px = dx.request(
        "price.bs", {"spot": spot, "strike": strike, "vol": iv, "tte_days": tte_days, "rate": rate}
    )["price"]
    assert sabr_px == pytest.approx(bs_px, abs=1e-9, rel=0.0)
