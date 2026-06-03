"""t-copula stress scenarios via the R worker (roadmap Thread C) — fake-bridge.

No R needed: a fake bridge stands in for ``RBridge.fit_copula``. Verifies the
t-copula path is taken when the bridge returns a valid ``nu`` (heavier joint
tails, ``scenario_type == "synthetic_t"``), and that a raising / malformed /
None / out-of-range bridge falls back to the Gaussian copula (``"synthetic"``)
with the same scenario count and no crash. The real round-trip (rvinecopulib/
copula) is gmk-verified — see test_r_bridge.py.
"""

from __future__ import annotations

import numpy as np

from sibyl.risk.stress_scenarios import StressConfig, StressScenarioGenerator

_N = 40


def _returns(seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    # 60 obs × 3 correlated assets.
    base = rng.standard_normal((60, 1)) * 0.02
    return base + rng.standard_normal((60, 3)) * 0.01


class _FakeCopulaBridge:
    def __init__(self, result: dict | None = None, exc: Exception | None = None) -> None:
        self._r = result
        self._exc = exc
        self.calls = 0

    def fit_copula(self, returns_matrix):  # noqa: ANN001
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return self._r


def _gen() -> StressScenarioGenerator:
    return StressScenarioGenerator(StressConfig(n_scenarios=_N), seed=123)


def _types(scenarios) -> set[str]:  # noqa: ANN001
    return {s.scenario_type for s in scenarios}


def test_none_bridge_uses_gaussian() -> None:
    s = _gen().generate(_returns(), ["A", "B", "C"])
    assert len(s) == _N
    assert _types(s) == {"synthetic"}


def test_valid_bridge_uses_t_copula() -> None:
    bridge = _FakeCopulaBridge(result={"nu": 5.0})
    s = _gen().generate(_returns(), ["A", "B", "C"], rbridge=bridge)
    assert bridge.calls == 1
    assert len(s) == _N
    assert _types(s) == {"synthetic_t"}


def test_raising_bridge_falls_back_to_gaussian() -> None:
    bridge = _FakeCopulaBridge(exc=RuntimeError("worker dead / copula missing"))
    s = _gen().generate(_returns(), ["A", "B", "C"], rbridge=bridge)
    assert len(s) == _N
    assert _types(s) == {"synthetic"}


def test_malformed_bridge_falls_back() -> None:
    bridge = _FakeCopulaBridge(result={"nu": "oops"})
    s = _gen().generate(_returns(), ["A", "B", "C"], rbridge=bridge)
    assert len(s) == _N
    assert _types(s) == {"synthetic"}


def test_out_of_range_nu_falls_back() -> None:
    # nu < 2 is rejected (unstable / not a valid t-copula df).
    bridge = _FakeCopulaBridge(result={"nu": 1.0})
    s = _gen().generate(_returns(), ["A", "B", "C"], rbridge=bridge)
    assert _types(s) == {"synthetic"}


def test_single_asset_falls_back() -> None:
    # A copula needs >= 2 assets; a 1-asset book uses the Gaussian path.
    bridge = _FakeCopulaBridge(result={"nu": 5.0})
    rng = np.random.default_rng(1)
    s = _gen().generate(rng.standard_normal((60, 1)) * 0.01, ["A"], rbridge=bridge)
    assert bridge.calls == 0  # never even queries R for a single asset
    assert _types(s) == {"synthetic"}


def test_t_copula_scenarios_are_finite() -> None:
    bridge = _FakeCopulaBridge(result={"nu": 4.0})
    s = _gen().generate(_returns(), ["A", "B", "C"], rbridge=bridge)
    for sc in s:
        assert np.all(np.isfinite(sc.returns))


def _joint_lower_coexceedance(scenarios, q: float = 5.0) -> float:  # noqa: ANN001
    """Fraction of scenarios where assets 0 AND 1 both fall below their qth pct."""
    mat = np.array([s.returns for s in scenarios])
    lo0 = np.percentile(mat[:, 0], q)
    lo1 = np.percentile(mat[:, 1], q)
    both = (mat[:, 0] <= lo0) & (mat[:, 1] <= lo1)
    return float(both.mean())


def test_t_copula_has_fatter_joint_lower_tail_than_gaussian() -> None:
    # G2 — the load-bearing claim the implementation previously did not prove:
    # a Student-t copula yields MORE joint lower-tail co-exceedance (assets
    # co-crashing) than a Gaussian copula. Marginals are identical between the
    # two paths (empirical-quantile back-transform), so the difference is purely
    # the dependence structure. Large N + fixed seed keeps the frequencies
    # stable; nu=2.5 gives strong tail dependence.
    n = 4000
    returns = _returns()
    gauss = StressScenarioGenerator(StressConfig(n_scenarios=n), seed=123).generate(
        returns, ["A", "B", "C"]
    )
    t_cop = StressScenarioGenerator(StressConfig(n_scenarios=n), seed=123).generate(
        returns, ["A", "B", "C"], rbridge=_FakeCopulaBridge(result={"nu": 2.5})
    )
    assert _types(t_cop) == {"synthetic_t"}
    t_coexc = _joint_lower_coexceedance(t_cop)
    g_coexc = _joint_lower_coexceedance(gauss)
    # Under independence the 5%×5% joint rate is ~0.25%; the t-copula should
    # sit well above the Gaussian one.
    assert t_coexc > g_coexc
