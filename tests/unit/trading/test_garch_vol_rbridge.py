"""GARCH-via-R (rugarch) integration + fallback guarantee (ADR-008).

Exercised with a *fake* bridge so these run without R; the real RBridge↔worker
round-trip lives in tests/unit/ipc/test_r_bridge.py. The point here is the
fallback guarantee: a missing/failing bridge must degrade to the scipy MLE loop,
never crash.
"""

from __future__ import annotations

import numpy as np

from sibyl.trading.garch_vol import GARCHVolPredictor


def _returns(n: int = 400, seed: int = 11) -> np.ndarray:
    rng = np.random.default_rng(seed)
    # mild GARCH-ish heteroskedasticity so the scipy path also fits
    vol = np.empty(n)
    vol[0] = 0.01
    eps = rng.standard_normal(n)
    for t in range(1, n):
        vol[t] = np.sqrt(1e-6 + 0.05 * (vol[t - 1] * eps[t - 1]) ** 2 + 0.90 * vol[t - 1] ** 2)
    return (vol * eps).astype(np.float64)


class _RaisingBridge:
    def fit_garch(self, *_a: object, **_k: object) -> dict:
        raise RuntimeError("worker dead")


class _FakeGarchBridge:
    def __init__(self, result: dict) -> None:
        self._r = result

    def fit_garch(self, returns: list[float]) -> dict:  # noqa: ANN001
        return self._r


_GOOD = {"omega": 1.5e-6, "alpha": 0.08, "beta": 0.90, "log_likelihood": -1234.5, "converged": True}


def test_rbridge_none_uses_scipy() -> None:
    p = GARCHVolPredictor(min_observations=30)
    params = p.fit(_returns(), rbridge=None)
    assert p.is_fitted
    assert params.omega > 0.0


def test_failing_bridge_falls_back_to_scipy() -> None:
    p = GARCHVolPredictor(min_observations=30)
    params = p.fit(_returns(), rbridge=_RaisingBridge())
    assert p.is_fitted  # scipy MLE still produced a fit
    assert params.omega > 0.0


def test_good_bridge_result_used() -> None:
    p = GARCHVolPredictor(min_observations=30)
    params = p.fit(_returns(), rbridge=_FakeGarchBridge(_GOOD))
    assert p.is_fitted
    assert abs(params.alpha - 0.08) < 1e-9  # R-supplied params drove the fit
    assert abs(params.beta - 0.90) < 1e-9


def test_non_converged_bridge_falls_back() -> None:
    p = GARCHVolPredictor(min_observations=30)
    params = p.fit(_returns(), rbridge=_FakeGarchBridge({**_GOOD, "converged": False}))
    assert p.is_fitted  # fell back to scipy
    # scipy params won't equal the (rejected) R alpha exactly
    assert not (abs(params.alpha - 0.08) < 1e-12 and abs(params.beta - 0.90) < 1e-12)


def test_malformed_bridge_result_falls_back() -> None:
    p = GARCHVolPredictor(min_observations=30)
    params = p.fit(_returns(), rbridge=_FakeGarchBridge({"omega": "nope"}))
    assert p.is_fitted  # fell back to scipy
    assert params.omega > 0.0
