"""tail_risk EVT-via-R integration + fallback guarantee (ADR-008).

The R path is exercised here with a *fake* bridge so these run without R; the
real RBridge↔worker round-trip lives in tests/unit/ipc/test_r_bridge.py (skips
if R is absent). The point here is the **fallback guarantee**: a missing or
failing bridge must degrade to the scipy path, never crash.
"""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.risk.tail_risk import TailRiskConfig, TailRiskEstimator


def _heavy_tailed_returns(n: int = 400, seed: int = 7) -> list[float]:
    rng = np.random.default_rng(seed)
    return [-x for x in (rng.pareto(3.0, size=n) * 0.01).tolist()]


class _RaisingBridge:
    def fit_evt(self, *_a: object, **_k: object) -> dict:
        raise RuntimeError("worker dead")


class _FakeBridge:
    def __init__(self, result: dict) -> None:
        self._r = result

    def fit_evt(self, losses, *, quantile=0.95, threshold_quantile=0.90) -> dict:  # noqa: ANN001
        return self._r


_GOOD = {
    "shape": 0.25,
    "scale": 0.02,
    "threshold": 0.03,
    "n_exceedances": 40,
    "shape_ci_lo": 0.05,
    "shape_ci_hi": 0.45,
}


def test_rbridge_none_uses_scipy_path() -> None:
    est = TailRiskEstimator(TailRiskConfig(min_observations=30))
    est.fit(_heavy_tailed_returns(), rbridge=None)
    assert est.fitted
    assert est.shape_ci is None  # scipy gives no shape CI


def test_failing_bridge_falls_back_to_scipy() -> None:
    est = TailRiskEstimator(TailRiskConfig(min_observations=30))
    est.fit(_heavy_tailed_returns(), rbridge=_RaisingBridge())
    assert est.fitted  # scipy fallback still produced a fit
    assert est.shape_ci is None


def test_good_bridge_result_used_with_ci() -> None:
    est = TailRiskEstimator(TailRiskConfig(min_observations=30))
    est.fit(_heavy_tailed_returns(), rbridge=_FakeBridge(_GOOD))
    assert est.fitted
    assert est.shape_ci == (0.05, 0.45)
    assert abs(est._c - 0.25) < 1e-9  # R-supplied shape drove the fit
    assert abs(est._u - 0.03) < 1e-9  # ...and threshold


def test_malformed_bridge_result_falls_back() -> None:
    est = TailRiskEstimator(TailRiskConfig(min_observations=30))
    est.fit(_heavy_tailed_returns(), rbridge=_FakeBridge({"shape": "not-a-number"}))
    assert est.fitted  # fell back to scipy
    assert est.shape_ci is None


@pytest.mark.parametrize(
    "bad_count",
    [0, -1, 10_000, "n_plus_1"],
    ids=["zero", "negative", "gt_n", "n_plus_1"],
)
def test_impossible_exceedance_count_from_bridge_falls_back(bad_count: object) -> None:
    """R's handle_fit_evt refuses n_exc < 10 itself, but the Python side must not
    accept a payload whose counts break 1 <= n_exc <= n: it would produce a
    'fitted' estimator that var() refuses on every call (TailFitInvariantError)
    until the next refit. Fall back to scipy instead, like any malformed payload.

    ``n_plus_1`` is the case three reviewers named independently as the mutation
    this test could not see: with only 0, -1 and 10_000 here, the upper bound
    could move OUTWARD to ``len(losses) + 1`` and every case stayed green, while
    `test_exceedance_count_at_the_bounds_is_accepted` pins the bounds only from
    the inside. n+1 is not an arbitrary probe either — an off-by-one in the R
    worker's exceedance count is precisely the payload bug this guard exists to
    intercept, and under the mutation it would be accepted, stored as
    ``n_exceed > n_total``, and turned into a hard gate block on every later
    call instead of a silent scipy fallback."""
    returns = _heavy_tailed_returns()
    if bad_count == "n_plus_1":
        bad_count = len([r for r in returns if r < 0]) + 1
    est = TailRiskEstimator(TailRiskConfig(min_observations=30))
    est.fit(returns, rbridge=_FakeBridge({**_GOOD, "n_exceedances": bad_count}))
    assert est.fitted  # scipy fallback produced the fit...
    assert est.shape_ci is None  # ...so the R CI was NOT taken
    assert 1 <= est._n_exceed <= est._n_total
    assert est.var(0.95) > 0.0  # and it does not refuse


@pytest.mark.parametrize("at_bound", [True, False], ids=["n_exc==n", "n_exc==1"])
def test_exceedance_count_at_the_bounds_is_accepted(at_bound: bool) -> None:
    """The ACCEPT cases at the two bounds, which the reject cases cannot supply.

    `test_impossible_exceedance_count_from_bridge_falls_back` only drives values
    OUTSIDE [1, n] (0, -1, 10_000), and a reject case fails only when a bound
    moves OUTWARD. Tightening the guard to `1 < n_exceed < len(losses)` — or to
    `n_exceed >= 10`, which every real R payload satisfies — leaves all three of
    them green while silently sending legitimate payloads to the scipy fallback.
    Only a case sitting ON each bound fails when the bound moves inward.
    """
    returns = _heavy_tailed_returns()
    n_losses = len([r for r in returns if r < 0])
    count = n_losses if at_bound else 1

    est = TailRiskEstimator(TailRiskConfig(min_observations=30))
    est.fit(returns, rbridge=_FakeBridge({**_GOOD, "n_exceedances": count}))

    assert est.fitted
    assert est.shape_ci == (0.05, 0.45), "the R payload was rejected at a legal bound"
    assert abs(est._c - 0.25) < 1e-9  # R-supplied shape drove the fit
    assert est._n_exceed == count
    assert est._n_total == n_losses


def test_null_ci_still_valid_fit() -> None:
    est = TailRiskEstimator(TailRiskConfig(min_observations=30))
    result = {**_GOOD, "shape_ci_lo": None, "shape_ci_hi": None}
    est.fit(_heavy_tailed_returns(), rbridge=_FakeBridge(result))
    assert est.fitted
    assert est.shape_ci is None  # null CI -> None, but the R fit was still used
    assert abs(est._c - 0.25) < 1e-9


# ── fit_weighted (the default EWMA path): keep weighted params, add R shape CI ──


def test_fit_weighted_captures_shape_ci_from_rbridge() -> None:
    # The default CVaRGate path. Weighted scipy params stand; the evd shape CI is
    # captured as an uncertainty signal when R is up.
    est = TailRiskEstimator(TailRiskConfig(min_observations=30, ewma_halflife_days=30.0))
    est.fit_weighted(_heavy_tailed_returns(), rbridge=_FakeBridge(_GOOD))
    assert est.fitted
    assert est.shape_ci == (0.05, 0.45)  # R CI attached
    # Params are the weighted scipy fit, NOT overridden to R's threshold 0.03.
    assert abs(est._u - 0.03) > 1e-9


def test_fit_weighted_rbridge_none_no_ci() -> None:
    est = TailRiskEstimator(TailRiskConfig(min_observations=30, ewma_halflife_days=30.0))
    est.fit_weighted(_heavy_tailed_returns(), rbridge=None)
    assert est.fitted
    assert est.shape_ci is None


def test_fit_weighted_raising_bridge_keeps_weighted_fit() -> None:
    est = TailRiskEstimator(TailRiskConfig(min_observations=30, ewma_halflife_days=30.0))
    est.fit_weighted(_heavy_tailed_returns(), rbridge=_RaisingBridge())
    assert est.fitted  # weighted scipy fit stands
    assert est.shape_ci is None
