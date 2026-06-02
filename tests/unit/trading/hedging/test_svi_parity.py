"""Runtime SVI parity: OCaml kernel (`svi.total_variance` / `svi.iv`) vs the
Python twin (`sibyl.domains.crypto.vol_surface`).

SVI is the ONE exotic with a genuine two-sided cross-language twin — both sides
evaluate the identical Gatheral closed form, which is pure arithmetic (no
transcendentals), so parity holds at 1e-12 (contrast BS at ~1e-4, where the
erf/norm_cdf implementations differ). Skips when the OCaml binary is absent. See
ADR-009.
"""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.vol_surface import SVIParams, VolSurfaceFitter, _svi_total_variance
from sibyl.ocaml import kernel

# (a, b, rho, m, sigma, log_moneyness, tte_years) — ATM / wings / skew / tenor.
_GRID = [
    (0.04, 0.10, -0.20, 0.00, 0.30, 0.00, 0.0822),
    (0.04, 0.10, -0.20, 0.00, 0.30, 0.20, 0.0822),
    (0.04, 0.10, -0.20, 0.00, 0.30, -0.20, 0.0822),
    (0.06, 0.15, -0.40, 0.05, 0.25, 0.10, 0.25),
    (0.02, 0.08, 0.10, -0.05, 0.40, -0.15, 0.50),
    (0.10, 0.20, -0.60, 0.00, 0.20, 0.00, 1.00),
]

_FITTER = VolSurfaceFitter()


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


@pytest.mark.parametrize(("a", "b", "rho", "m", "sigma", "k", "tte"), _GRID)
def test_svi_total_variance_matches_python(dx, a, b, rho, m, sigma, k, tte) -> None:
    r = dx.request(
        "svi.total_variance",
        {"a": a, "b": b, "rho": rho, "m": m, "sigma": sigma, "log_moneyness": k},
    )
    p = SVIParams(a=a, b=b, rho=rho, m=m, sigma=sigma)
    expected = float(_svi_total_variance(k, p))
    # Pure arithmetic both sides → near-bit-identical (only float op order differs).
    assert r["total_variance"] == pytest.approx(expected, rel=1e-12, abs=1e-15)


@pytest.mark.parametrize(("a", "b", "rho", "m", "sigma", "k", "tte"), _GRID)
def test_svi_iv_matches_python(dx, a, b, rho, m, sigma, k, tte) -> None:
    r = dx.request(
        "svi.iv",
        {"a": a, "b": b, "rho": rho, "m": m, "sigma": sigma, "log_moneyness": k, "tte_years": tte},
    )
    p = SVIParams(a=a, b=b, rho=rho, m=m, sigma=sigma)
    expected = _FITTER.interpolate_vol(p, k, tte)
    assert r["iv"] == pytest.approx(expected, rel=1e-12, abs=1e-15)


def test_perturbing_one_side_breaks_parity(dx) -> None:
    """ADR-009 acceptance: the assertion has teeth. Bump sigma on the Python
    side only and confirm the kernel value no longer matches."""
    base = {"a": 0.04, "b": 0.10, "rho": -0.20, "m": 0.00, "sigma": 0.30, "log_moneyness": 0.10}
    r = dx.request("svi.total_variance", base)
    perturbed = SVIParams(a=0.04, b=0.10, rho=-0.20, m=0.00, sigma=0.31)  # sigma + 0.01
    expected_perturbed = float(_svi_total_variance(0.10, perturbed))
    assert r["total_variance"] != pytest.approx(expected_perturbed, rel=1e-12)
