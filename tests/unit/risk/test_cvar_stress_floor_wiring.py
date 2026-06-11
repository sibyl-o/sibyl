"""Workstream 3: the callable surface for the CVaR Student-t copula stress floor.

`build_basket_returns_matrix` (the shared cross-asset matrix builder) and
`RiskManager.refit_cvar_stress_floor` (the delegator that makes the previously
dead `CVaRGate.refit_stress_floor` reachable from the live risk manager). The
floor can only ever TIGHTEN the gate, and everything is fail-soft.
"""

from __future__ import annotations

import numpy as np

from sibyl.risk.risk_manager import RiskManager
from sibyl.risk.stress_scenarios import DEFAULT_COPULA_BASKET, build_basket_returns_matrix
from sibyl.risk.tail_risk import CVaRGate


def _price_df(seed: int):
    import pandas as pd

    rng = np.random.default_rng(seed)
    dates = pd.date_range("2026-01-01", periods=60, freq="D")
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, 60)))
    return pd.DataFrame({"date": dates, "close": close})


class TestBuildBasketReturnsMatrix:
    def test_happy_path(self, monkeypatch):
        import sibyl.domains.equities.data.store as store_mod

        class _FakeStore:
            def __init__(self, *a, **k):
                pass

            def load_prices(self, ticker, start, end):
                return _price_df(abs(hash(ticker)) % 1000)

        monkeypatch.setattr(store_mod, "EquityDataStore", _FakeStore)
        out = build_basket_returns_matrix(data_dir="x", basket=("SPY", "QQQ", "IWM"))
        assert out is not None
        returns, names = out
        assert returns.shape[1] == 3
        assert returns.shape[0] >= 30
        assert names == ["SPY", "QQQ", "IWM"]

    def test_insufficient_names_returns_none(self, monkeypatch):
        import sibyl.domains.equities.data.store as store_mod

        class _EmptyStore:
            def __init__(self, *a, **k):
                pass

            def load_prices(self, *a, **k):
                return None  # no data for any name

        monkeypatch.setattr(store_mod, "EquityDataStore", _EmptyStore)
        # Off-gmk the price store is empty → None (caller leaves the floor as-is).
        assert build_basket_returns_matrix(data_dir="x") is None

    def test_error_is_swallowed_to_none(self, monkeypatch):
        import sibyl.domains.equities.data.store as store_mod

        class _BoomStore:
            def __init__(self, *a, **k):
                raise RuntimeError("store exploded")

        monkeypatch.setattr(store_mod, "EquityDataStore", _BoomStore)
        assert build_basket_returns_matrix(data_dir="x") is None

    def test_default_basket_is_diverse(self):
        # Equity / size / rates / gold / credit — must carry joint-tail signal.
        assert "SPY" in DEFAULT_COPULA_BASKET
        assert "TLT" in DEFAULT_COPULA_BASKET  # rates
        assert len(DEFAULT_COPULA_BASKET) >= 4


class TestRefitDelegator:
    def test_no_gate_returns_none(self):
        rm = RiskManager(bankroll_cents=100_000)
        assert rm.refit_cvar_stress_floor(np.zeros((40, 3)), {"a": 1.0}) is None

    def test_forwards_to_gate_and_floor_nonneg(self):
        gate = CVaRGate()
        rm = RiskManager(bankroll_cents=100_000, cvar_gate=gate)
        mat = np.random.default_rng(0).normal(0.0, 0.02, (60, 3))
        weights = {"a": 1 / 3, "b": 1 / 3, "c": 1 / 3}
        floor = rm.refit_cvar_stress_floor(mat, weights)
        assert isinstance(floor, int)
        assert floor >= 0  # floor is non-negative → can only tighten the gate

    def test_degenerate_matrix_is_fail_soft(self):
        gate = CVaRGate()
        rm = RiskManager(bankroll_cents=100_000, cvar_gate=gate)
        # 1-D / empty matrix → gate leaves the floor unchanged (0), no raise.
        assert rm.refit_cvar_stress_floor(np.zeros((0, 0)), {}) == 0
