"""Parity test: R evd::fpot vs scipy genpareto on identical loss series (D15).

The CVaR gate fits a GPD tail two ways: the R/EVT path (``RBridge.fit_evt`` →
``evd::fpot``) and the scipy fallback (``genpareto.fit`` on the same
exceedances, see ``tail_risk.py``). A systematic divergence between them would
shift CVaR thresholds depending on whether R is up — silently changing
risk-gate decisions. This asserts the two agree on identical data.

The R arm skips gracefully when Rscript is absent (CI / Mac without R) or the R
worker can't start (evd/jsonlite missing — renv not restored). It is exercised
on gmk after ``renv::restore()``. The scipy arm always runs.
"""

from __future__ import annotations

import numpy as np
import pytest
from scipy.stats import genpareto

from sibyl.ipc import r_bridge

_SEED = 17
_N = 600  # enough losses for a stable GPD MLE on both sides
_THRESHOLD_QUANTILE = 0.90
# Tolerance on GPD shape (ξ) and scale (σ). R uses stats::quantile(type=7)
# interpolation for the threshold; the scipy mirror uses a truncating index, so
# the threshold (and hence the MLE) differ slightly. ±0.15 absolute is generous
# enough for that while still catching a sign flip or order-of-magnitude drift.
_SHAPE_TOL = 0.15
_SCALE_TOL_REL = 0.30  # scale is O(10s); compare relative


def _pareto_losses(n: int = _N, seed: int = _SEED) -> list[float]:
    """Positive loss magnitudes from a Pareto(3) tail (mirrors test_r_bridge)."""
    rng = np.random.default_rng(seed)
    return (rng.pareto(3.0, size=n) * 100).tolist()


def _scipy_shape_scale(losses: list[float], threshold_quantile: float) -> tuple[float, float]:
    """scipy GPD fit on exceedances, mirroring the tail_risk.py fallback path."""
    losses_sorted = sorted(losses)
    threshold_idx = min(int(len(losses_sorted) * threshold_quantile), len(losses_sorted) - 2)
    u = losses_sorted[threshold_idx]
    exceedances = [loss - u for loss in losses_sorted if loss > u]
    assert len(exceedances) >= 3, "too few exceedances — raise _N"
    c, _loc, sigma = genpareto.fit(exceedances, floc=0)
    return float(c), float(sigma)


def _acquire_bridge() -> r_bridge.RBridge:
    """Warm RBridge, or pytest.skip if R is unavailable (mirrors _make_bridge)."""
    try:
        r_bridge.rscript_path()
    except r_bridge.RWorkerUnavailable:
        pytest.skip("Rscript not on PATH — R arm of parity test skipped")
    for vanilla in (False, True):
        br = r_bridge.RBridge(vanilla=vanilla)
        try:
            br.ping()
            return br
        except r_bridge.RWorkerError:
            br.close()
    pytest.skip("R worker can't start (evd/jsonlite missing — renv not restored?)")


def test_scipy_fits_pareto_losses() -> None:
    """Sanity: the scipy mirror produces a finite positive-scale GPD fit.

    Always runs (no R needed) — guards the comparison fixture itself.
    """
    shape, scale = _scipy_shape_scale(_pareto_losses(), _THRESHOLD_QUANTILE)
    assert np.isfinite(shape)
    assert scale > 0


def test_r_evt_vs_scipy_genpareto_parity() -> None:
    """R evd::fpot and scipy genpareto agree on shape + scale for the same data."""
    losses = _pareto_losses()
    br = _acquire_bridge()
    try:
        r_res = br.fit_evt(losses, quantile=0.95, threshold_quantile=_THRESHOLD_QUANTILE)
    finally:
        br.close()
    r_shape, r_scale = float(r_res["shape"]), float(r_res["scale"])
    s_shape, s_scale = _scipy_shape_scale(losses, _THRESHOLD_QUANTILE)

    assert abs(r_shape - s_shape) < _SHAPE_TOL, (
        f"GPD shape diverges: R={r_shape:.4f} scipy={s_shape:.4f} "
        f"(tol {_SHAPE_TOL}) — CVaR thresholds would differ by R-availability"
    )
    rel = abs(r_scale - s_scale) / max(abs(s_scale), 1e-9)
    assert rel < _SCALE_TOL_REL, (
        f"GPD scale diverges: R={r_scale:.4f} scipy={s_scale:.4f} "
        f"(rel {rel:.3f} > {_SCALE_TOL_REL})"
    )


def test_r_evt_shape_sign_consistent_with_scipy() -> None:
    """The two paths must at least agree on tail-shape SIGN (heavy vs light).

    A sign flip would mean one path sees a heavy tail and the other a bounded
    one — the most dangerous divergence for a risk gate.
    """
    losses = _pareto_losses()
    br = _acquire_bridge()
    try:
        r_res = br.fit_evt(losses, quantile=0.95, threshold_quantile=_THRESHOLD_QUANTILE)
    finally:
        br.close()
    r_shape = float(r_res["shape"])
    s_shape, _ = _scipy_shape_scale(losses, _THRESHOLD_QUANTILE)
    # Pareto(3) → positive shape on both. Allow near-zero noise but not a flip.
    if abs(r_shape) > 0.02 and abs(s_shape) > 0.02:
        assert (r_shape > 0) == (s_shape > 0), (
            f"tail-shape sign flip: R={r_shape:.4f} scipy={s_shape:.4f}"
        )
