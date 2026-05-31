"""Runtime BS pricing parity: OCaml kernel (`price.bs`) vs Python `bs.py`.

The validation harness for roadmap A1 — it confirms the live ``DxKernel`` daemon
prices Black-Scholes identically to the canonical Python ``sibyl.pricing.bs``
over a grid. This is the cross-language check that GATES the A3 crypto-pricer
migration (see docs/adr/010): only once OCaml ⟷ Python pricing parity is proven
should crypto's hand-rolled pricers be swapped for kernel calls. Skips when the
OCaml binary is absent (the static golden contract lives in
tests/shared_test_vectors/bs_reference.json).
"""

from __future__ import annotations

import pytest

from sibyl.ocaml import kernel
from sibyl.pricing.bs import bs_greeks

# (spot, strike, vol, tte_years, rate, is_put) — pass tte_days = tte_years*365
# so both sides use the identical year-fraction (the daemon divides by 365).
_GRID = [
    (100.0, 100.0, 0.30, 30.0 / 365.0, 0.05, False),
    (100.0, 110.0, 0.30, 90.0 / 365.0, 0.05, False),
    (90.0, 100.0, 0.40, 60.0 / 365.0, 0.05, True),
    (150.0, 100.0, 0.25, 0.25, 0.05, False),
    (100.0, 100.0, 1.00, 30.0 / 365.0, 0.05, False),
    (100.0, 100.0, 0.20, 1.0, 0.0, False),
]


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


@pytest.mark.parametrize(("spot", "strike", "vol", "tte", "rate", "is_put"), _GRID)
def test_price_bs_matches_python(dx, spot, strike, vol, tte, rate, is_put) -> None:
    g = bs_greeks(spot, strike, tte, vol, rate, "put" if is_put else "call")
    r = dx.request(
        "price.bs",
        {
            "spot": spot,
            "strike": strike,
            "vol": vol,
            "tte_days": tte * 365.0,
            "rate": rate,
            "is_put": is_put,
        },
    )
    # Cross-language BS parity is now ~bit-identical (≤1e-12, only float op-order
    # differs). OCaml's norm_cdf is a CPython-erf port (Math_utils.erfc) matching
    # bs.py's math.erfc, so the old ~1e-4 Abramowitz-Stegun gap is CLOSED — this
    # is the same 1e-12 bar as the NN parity. rel=0.0 forces a true absolute
    # bound (pytest.approx's default rel=1e-6 would otherwise dominate). See
    # ADR-009 + the erf-accurate norm_cdf upgrade.
    assert r["price"] == pytest.approx(g.price, abs=1e-12, rel=0.0)
    assert r["delta"] == pytest.approx(g.delta, abs=1e-12, rel=0.0)
    assert r["gamma"] == pytest.approx(g.gamma, abs=1e-12, rel=0.0)
    # The daemon returns raw OCaml vega/rho (per unit vol/rate); bs.py is per-1%.
    assert r["vega"] / 100.0 == pytest.approx(g.vega, abs=1e-12, rel=0.0)
    assert r["rho"] / 100.0 == pytest.approx(g.rho, abs=1e-12, rel=0.0)
    assert r["theta"] == pytest.approx(g.theta, abs=1e-12, rel=0.0)
