"""Festina covariance provider — pure core + cached-store layer, both fail-safe."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd

from sibyl.trading.festina.covariance import build_covariance_from_store, returns_to_covariance


def _closes_from_returns(returns: list[float], start: float = 100.0) -> list[float]:
    out = [start]
    for r in returns:
        out.append(out[-1] * (1.0 + r))
    return out


def _is_psd_symmetric(cov: dict[str, dict[str, float]]) -> bool:
    tickers = sorted(cov)
    m = np.array([[cov[a][b] for b in tickers] for a in tickers])
    return bool(np.allclose(m, m.T, atol=1e-9) and np.linalg.eigvalsh(m).min() >= -1e-8)


# ── returns_to_covariance (pure) ─────────────────────────────────────


def test_positively_correlated_pair_has_positive_offdiag():
    r = [0.01, -0.02, 0.015, -0.01, 0.02] * 20  # 100 returns
    closes = _closes_from_returns(r)
    cov = returns_to_covariance({"AAA": closes, "BBB": closes}, min_obs=10)
    assert cov is not None
    assert cov["AAA"]["BBB"] > 0  # move together → positive covariance
    assert _is_psd_symmetric(cov)


def test_anticorrelated_pair_has_negative_offdiag():
    r = [0.01, -0.02, 0.015, -0.01, 0.02] * 20
    cov = returns_to_covariance(
        {"AAA": _closes_from_returns(r), "BBB": _closes_from_returns([-x for x in r])},
        min_obs=10,
    )
    assert cov is not None
    assert cov["AAA"]["BBB"] < 0  # opposite moves → negative covariance
    assert _is_psd_symmetric(cov)


def test_insufficient_observations_returns_none():
    closes = _closes_from_returns([0.01] * 5)  # 6 closes → 5 returns
    assert returns_to_covariance({"AAA": closes, "BBB": closes}, min_obs=60) is None


def test_single_ticker_returns_none():
    assert returns_to_covariance({"AAA": _closes_from_returns([0.01] * 100)}, min_obs=10) is None


def test_ragged_series_returns_none():
    assert (
        returns_to_covariance(
            {"AAA": _closes_from_returns([0.01] * 100), "BBB": _closes_from_returns([0.01] * 80)},
            min_obs=10,
        )
        is None
    )


def test_nonpositive_close_returns_none():
    bad = _closes_from_returns([0.01] * 100)
    bad[10] = 0.0  # a zero close → fail-safe
    assert (
        returns_to_covariance({"AAA": bad, "BBB": _closes_from_returns([0.01] * 100)}, min_obs=10)
        is None
    )


# ── build_covariance_from_store (cache-sourced, mocked store) ─────────


class _FakeStore:
    """load_prices returns a (date, close) DataFrame per ticker, or empty/raises."""

    def __init__(self, panels: dict[str, pd.DataFrame], *, raise_on: set[str] | None = None):
        self._panels = panels
        self._raise_on = raise_on or set()

    def load_prices(self, ticker, start=None, end=None):
        if ticker in self._raise_on:
            raise RuntimeError("boom")
        return self._panels.get(ticker, pd.DataFrame())


def _panel(n: int, ret: float) -> pd.DataFrame:
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(n)]
    closes = _closes_from_returns([ret] * (n - 1))
    return pd.DataFrame({"date": days, "close": closes})


def test_build_happy_path_covers_all_tickers():
    panels = {"AAA": _panel(80, 0.01), "BBB": _panel(80, -0.005)}
    cov = build_covariance_from_store(["AAA", "BBB"], store=_FakeStore(panels), min_obs=10)
    assert cov is not None
    assert set(cov) == {"AAA", "BBB"}
    assert _is_psd_symmetric(cov)


def test_build_aligns_across_date_and_datetime_types():
    # The cache returns a `date` column of datetime/Timestamp objects; a date-typed
    # source must still intersect (calendar day), not silently disable the penalty.
    from datetime import datetime

    days_dt = [datetime(2026, 1, 1, 4, 0) + timedelta(days=i) for i in range(80)]
    days_d = [date(2026, 1, 1) + timedelta(days=i) for i in range(80)]
    closes = _closes_from_returns([0.01] * 79)
    a = pd.DataFrame({"date": days_dt, "close": closes})  # datetime keys
    b = pd.DataFrame({"date": days_d, "close": closes})  # date keys
    cov = build_covariance_from_store(
        ["AAA", "BBB"], store=_FakeStore({"AAA": a, "BBB": b}), min_obs=10
    )
    assert cov is not None
    assert set(cov) == {"AAA", "BBB"}
    assert _is_psd_symmetric(cov)


def test_build_handles_utc_timestamp_date_column():
    # The REAL EquityDataStore.load_prices returns `date` as datetime64[ns, UTC]
    # (pd.Timestamp), not naive date/datetime. _as_date must normalize these to a
    # calendar day so the intersection works — lock in the production dtype contract.
    days = pd.to_datetime([date(2026, 1, 1) + timedelta(days=i) for i in range(80)], utc=True)
    panels = {
        "AAA": pd.DataFrame({"date": days, "close": _closes_from_returns([0.01] * 79)}),
        "BBB": pd.DataFrame({"date": days, "close": _closes_from_returns([-0.005] * 79)}),
    }
    cov = build_covariance_from_store(["AAA", "BBB"], store=_FakeStore(panels), min_obs=10)
    assert cov is not None
    assert set(cov) == {"AAA", "BBB"}
    assert _is_psd_symmetric(cov)


def test_build_failsafe_when_a_ticker_absent_from_cache():
    panels = {"AAA": _panel(80, 0.01)}  # BBB absent → empty df
    cov = build_covariance_from_store(["AAA", "BBB"], store=_FakeStore(panels), min_obs=10)
    assert cov is None


def test_build_failsafe_when_load_raises():
    panels = {"AAA": _panel(80, 0.01), "BBB": _panel(80, 0.01)}
    store = _FakeStore(panels, raise_on={"BBB"})
    assert build_covariance_from_store(["AAA", "BBB"], store=store, min_obs=10) is None


def test_build_failsafe_when_too_few_common_dates():
    # Disjoint date ranges → tiny intersection → None.
    a = pd.DataFrame(
        {"date": [date(2026, 1, 1) + timedelta(days=i) for i in range(80)], "close": [100.0] * 80}
    )
    b = pd.DataFrame(
        {"date": [date(2026, 6, 1) + timedelta(days=i) for i in range(80)], "close": [100.0] * 80}
    )
    cov = build_covariance_from_store(
        ["AAA", "BBB"], store=_FakeStore({"AAA": a, "BBB": b}), min_obs=10
    )
    assert cov is None


def test_build_single_ticker_returns_none():
    store = _FakeStore({"AAA": _panel(80, 0.01)})
    assert build_covariance_from_store(["AAA"], store=store, min_obs=10) is None
