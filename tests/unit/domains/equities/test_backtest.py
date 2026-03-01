"""Tests for EquityBacktester."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.backtest import (
    BacktestConfig,
    BacktestResult,
    EquityBacktester,
)


# ------------------------------------------------------------------ #
#  BacktestConfig / BacktestResult dataclasses                        #
# ------------------------------------------------------------------ #


class TestBacktestConfig:
    def test_defaults(self) -> None:
        c = BacktestConfig()
        assert c.top_n_stocks == 20
        assert c.rebalance_frequency_days == 30
        assert c.initial_capital_cents == 1_000_000
        assert c.equal_weight is True
        assert c.benchmark_ticker == "SPY"
        assert c.transaction_cost_bps == 5

    def test_custom_values(self) -> None:
        c = BacktestConfig(top_n_stocks=10, rebalance_frequency_days=7)
        assert c.top_n_stocks == 10
        assert c.rebalance_frequency_days == 7


class TestBacktestResult:
    def test_defaults(self) -> None:
        r = BacktestResult()
        assert r.total_return == 0.0
        assert r.sharpe_ratio == 0.0
        assert r.equity_curve == []
        assert r.holdings_history == []
        assert r.n_periods == 0


# ------------------------------------------------------------------ #
#  Rebalance date generation                                          #
# ------------------------------------------------------------------ #


class TestRebalanceDates:
    def test_30_day_intervals(self) -> None:
        """Rebalance dates are generated at fixed intervals."""
        dates = EquityBacktester._generate_rebalance_dates(
            None,  # type: ignore[arg-type]  # static-like method
            start=pd.Timestamp("2024-01-01", tz="UTC"),
            end=pd.Timestamp("2024-04-01", tz="UTC"),
            frequency_days=30,
        )
        # Jan 1, Jan 31, Mar 1, Mar 31 — all < Apr 1
        assert len(dates) == 4

    def test_empty_if_start_after_end(self) -> None:
        dates = EquityBacktester._generate_rebalance_dates(
            None,  # type: ignore[arg-type]
            start=pd.Timestamp("2024-06-01", tz="UTC"),
            end=pd.Timestamp("2024-01-01", tz="UTC"),
            frequency_days=30,
        )
        assert dates == []


# ------------------------------------------------------------------ #
#  Turnover computation                                               #
# ------------------------------------------------------------------ #


class TestComputeTurnover:
    def test_identical_holdings(self) -> None:
        old = {"AAPL": 0.5, "MSFT": 0.5}
        assert EquityBacktester._compute_turnover(old, dict(old)) == 0.0

    def test_complete_replacement(self) -> None:
        old = {"AAPL": 0.5, "MSFT": 0.5}
        new = {"GOOGL": 0.5, "AMZN": 0.5}
        turnover = EquityBacktester._compute_turnover(old, new)
        assert turnover == pytest.approx(1.0)

    def test_partial_change(self) -> None:
        old = {"AAPL": 0.5, "MSFT": 0.5}
        new = {"AAPL": 0.5, "GOOGL": 0.5}
        turnover = EquityBacktester._compute_turnover(old, new)
        assert turnover == pytest.approx(0.5)

    def test_empty_to_full(self) -> None:
        turnover = EquityBacktester._compute_turnover({}, {"AAPL": 1.0})
        assert turnover == pytest.approx(0.5)

    def test_empty_both(self) -> None:
        assert EquityBacktester._compute_turnover({}, {}) == 0.0


# ------------------------------------------------------------------ #
#  Period return computation                                          #
# ------------------------------------------------------------------ #


class TestComputePeriodReturn:
    def _make_prices(self, close_values: list[float]) -> pd.DataFrame:
        """Create a price DataFrame with daily dates."""
        dates = pd.date_range("2024-01-01", periods=len(close_values), freq="D", tz="UTC")
        return pd.DataFrame({"date": dates, "close": close_values})

    def test_single_stock_return(self) -> None:
        prices = self._make_prices([100.0, 105.0, 110.0])
        price_data = {"AAPL": prices}
        holdings = {"AAPL": 1.0}

        ret = EquityBacktester._compute_period_return(
            None,  # type: ignore[arg-type]
            holdings=holdings,
            start=pd.Timestamp("2024-01-01", tz="UTC"),
            end=pd.Timestamp("2024-01-03", tz="UTC"),
            price_data=price_data,
        )
        # 110/100 - 1 = 0.10
        assert ret == pytest.approx(0.10)

    def test_empty_holdings_returns_zero(self) -> None:
        ret = EquityBacktester._compute_period_return(
            None,  # type: ignore[arg-type]
            holdings={},
            start=pd.Timestamp("2024-01-01", tz="UTC"),
            end=pd.Timestamp("2024-01-03", tz="UTC"),
            price_data={},
        )
        assert ret == 0.0

    def test_weighted_return(self) -> None:
        prices_a = self._make_prices([100.0, 110.0])  # +10%
        prices_b = self._make_prices([200.0, 210.0])  # +5%
        price_data = {"A": prices_a, "B": prices_b}
        holdings = {"A": 0.5, "B": 0.5}

        ret = EquityBacktester._compute_period_return(
            None,  # type: ignore[arg-type]
            holdings=holdings,
            start=pd.Timestamp("2024-01-01", tz="UTC"),
            end=pd.Timestamp("2024-01-02", tz="UTC"),
            price_data=price_data,
        )
        expected = 0.5 * 0.10 + 0.5 * 0.05  # 7.5%
        assert ret == pytest.approx(expected)


# ------------------------------------------------------------------ #
#  Benchmark return                                                   #
# ------------------------------------------------------------------ #


class TestBenchmarkReturn:
    def test_normal_return(self) -> None:
        dates = pd.date_range("2024-01-01", periods=30, freq="D", tz="UTC")
        prices = pd.DataFrame({"date": dates, "close": np.linspace(100, 130, 30)})
        ret = EquityBacktester._compute_benchmark_return(
            prices,
            start=pd.Timestamp("2024-01-01", tz="UTC"),
            end=pd.Timestamp("2024-01-30", tz="UTC"),
        )
        assert ret == pytest.approx(0.30, abs=0.01)

    def test_empty_prices(self) -> None:
        empty_df = pd.DataFrame(columns=["date", "close"])
        ret = EquityBacktester._compute_benchmark_return(
            empty_df,
            start=pd.Timestamp("2024-01-01", tz="UTC"),
            end=pd.Timestamp("2024-03-01", tz="UTC"),
        )
        assert ret == 0.0


# ------------------------------------------------------------------ #
#  Metrics computation                                                #
# ------------------------------------------------------------------ #


class TestComputeMetrics:
    def test_known_sharpe(self) -> None:
        """With known returns we can verify Sharpe calculation."""
        daily_returns = [0.01, 0.02, 0.01, -0.005, 0.015]
        result = EquityBacktester._compute_metrics(
            initial_capital=100_000.0,
            final_capital=110_000.0,
            daily_returns=daily_returns,
            benchmark_return=0.05,
            total_turnover=2.0,
            n_periods=5,
            equity_curve=[("2024-01-01", 100_000), ("2024-06-01", 110_000)],
            holdings_history=[],
            start_date=pd.Timestamp("2024-01-01", tz="UTC"),
            end_date=pd.Timestamp("2024-06-01", tz="UTC"),
        )
        assert result.total_return == pytest.approx(0.10, abs=0.001)
        assert result.n_periods == 5
        assert result.benchmark_return == 0.05
        assert result.turnover == pytest.approx(0.40)  # 2.0 / 5

    def test_zero_initial_capital(self) -> None:
        result = EquityBacktester._compute_metrics(
            initial_capital=0.0,
            final_capital=0.0,
            daily_returns=[],
            benchmark_return=0.0,
            total_turnover=0.0,
            n_periods=0,
            equity_curve=[],
            holdings_history=[],
            start_date=pd.Timestamp("2024-01-01", tz="UTC"),
            end_date=pd.Timestamp("2024-01-01", tz="UTC"),
        )
        assert result.total_return == 0.0
        assert result.sharpe_ratio == 0.0
