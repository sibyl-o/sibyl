"""Tests for EarningsFetcher.compute_earnings_event_signals."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.data.earnings_fetcher import EarningsFetcher


def _make_prices(start: str, n: int, base: float = 100.0, step: float = 1.0) -> pd.DataFrame:
    """Create a simple prices DataFrame with business-day dates."""
    dates = pd.bdate_range(start, periods=n)
    closes = [base + i * step for i in range(n)]
    return pd.DataFrame({"date": dates, "close": closes})


def _make_history(
    dates: list[str],
    surprises: list[float] | None = None,
) -> list[dict]:
    """Create earnings history records (most-recent first)."""
    if surprises is None:
        surprises = [5.0] * len(dates)
    return [{"date": d, "surprise_pct": s} for d, s in zip(dates, surprises)]


# ------------------------------------------------------------------ #
#  Empty / missing inputs                                             #
# ------------------------------------------------------------------ #


class TestEmptyInputs:
    def test_empty_history_returns_nan_defaults(self) -> None:
        prices = _make_prices("2024-01-02", 30)
        result = EarningsFetcher.compute_earnings_event_signals([], prices, as_of=date(2024, 2, 1))
        assert np.isnan(result["days_since_earnings"])
        assert np.isnan(result["earnings_drift_5d"])
        assert np.isnan(result["earnings_drift_20d"])
        assert np.isnan(result["surprise_vs_history"])

    def test_empty_prices_returns_nan_defaults(self) -> None:
        history = _make_history(["2024-01-15"])
        result = EarningsFetcher.compute_earnings_event_signals(
            history, pd.DataFrame(), as_of=date(2024, 2, 1)
        )
        assert np.isnan(result["days_since_earnings"])
        assert np.isnan(result["earnings_drift_5d"])
        assert np.isnan(result["earnings_drift_20d"])
        assert np.isnan(result["surprise_vs_history"])

    def test_both_empty_returns_nan_defaults(self) -> None:
        result = EarningsFetcher.compute_earnings_event_signals(
            [], pd.DataFrame(), as_of=date(2024, 2, 1)
        )
        assert all(np.isnan(v) for v in result.values())


# ------------------------------------------------------------------ #
#  days_since_earnings                                                #
# ------------------------------------------------------------------ #


class TestDaysSinceEarnings:
    def test_counts_trading_days_correctly(self) -> None:
        # Earnings on 2024-01-15 (Monday).
        # Prices from 2024-01-02 through ~40 trading days.
        prices = _make_prices("2024-01-02", 40)
        history = _make_history(["2024-01-15"])
        as_of = date(2024, 1, 22)  # One week later (Monday)

        result = EarningsFetcher.compute_earnings_event_signals(history, prices, as_of=as_of)

        # Trading days strictly after 2024-01-15 through 2024-01-22:
        # 16(Tue), 17(Wed), 18(Thu), 19(Fri), 22(Mon) = 5 trading days
        assert result["days_since_earnings"] == 5.0

    def test_as_of_none_leaves_days_since_nan(self) -> None:
        prices = _make_prices("2024-01-02", 40)
        history = _make_history(["2024-01-15"])

        result = EarningsFetcher.compute_earnings_event_signals(history, prices, as_of=None)
        assert np.isnan(result["days_since_earnings"])

    def test_as_of_same_day_as_earnings_returns_zero(self) -> None:
        prices = _make_prices("2024-01-02", 40)
        history = _make_history(["2024-01-15"])
        as_of = date(2024, 1, 15)

        result = EarningsFetcher.compute_earnings_event_signals(history, prices, as_of=as_of)
        # No trading days strictly after earnings and <= as_of when they're the same day
        assert result["days_since_earnings"] == 0.0


# ------------------------------------------------------------------ #
#  earnings_drift_5d / earnings_drift_20d                             #
# ------------------------------------------------------------------ #


class TestEarningsDrift:
    def test_drift_5d_computed_correctly(self) -> None:
        # Earnings on 2024-01-15. Prices from 2024-01-02 with step=1.
        # Price on 2024-01-15 is base + index_of_that_date * step.
        # We need >= 6 prices starting from the earnings date.
        prices = _make_prices("2024-01-02", 40, base=100.0, step=1.0)
        history = _make_history(["2024-01-15"])

        result = EarningsFetcher.compute_earnings_event_signals(
            history, prices, as_of=date(2024, 2, 1)
        )

        # post_prices starts at 2024-01-15 (index 0 in post series).
        # base_price = close on 2024-01-15.
        # drift_5d = post_prices.iloc[5] / base_price - 1.0
        # The earnings date is the 10th business day from 2024-01-02 (0-indexed: 9).
        # base_price = 100 + 9 = 109.  iloc[5] is 5 trading days later = 100 + 14 = 114.
        # drift_5d = 114 / 109 - 1.0
        expected = 114.0 / 109.0 - 1.0
        assert result["earnings_drift_5d"] == pytest.approx(expected, rel=1e-6)

    def test_drift_20d_computed_correctly(self) -> None:
        prices = _make_prices("2024-01-02", 40, base=100.0, step=1.0)
        history = _make_history(["2024-01-15"])

        result = EarningsFetcher.compute_earnings_event_signals(
            history, prices, as_of=date(2024, 2, 28)
        )

        # base at 2024-01-15 is index 9 -> 109.  iloc[20] is index 29 -> 129.
        expected = 129.0 / 109.0 - 1.0
        assert result["earnings_drift_20d"] == pytest.approx(expected, rel=1e-6)

    def test_exactly_6_post_prices_gives_drift_5d_but_not_20d(self) -> None:
        # Create prices so exactly 6 fall on or after the earnings date.
        # Earnings on 2024-01-15. 6 business days: 15, 16, 17, 18, 19, 22.
        # Need prices from 2024-01-15 through 2024-01-22 = 6 business days.
        prices = _make_prices("2024-01-15", 6, base=100.0, step=2.0)
        history = _make_history(["2024-01-15"])

        result = EarningsFetcher.compute_earnings_event_signals(
            history, prices, as_of=date(2024, 1, 25)
        )

        # base = 100, iloc[5] = 100 + 5*2 = 110 => drift = 0.10
        assert result["earnings_drift_5d"] == pytest.approx(0.10, rel=1e-6)
        assert np.isnan(result["earnings_drift_20d"])

    def test_fewer_than_6_post_prices_gives_no_drift_5d(self) -> None:
        # Only 5 post-earnings prices (indices 0..4).
        prices = _make_prices("2024-01-15", 5, base=100.0, step=2.0)
        history = _make_history(["2024-01-15"])

        result = EarningsFetcher.compute_earnings_event_signals(
            history, prices, as_of=date(2024, 1, 25)
        )

        assert np.isnan(result["earnings_drift_5d"])
        assert np.isnan(result["earnings_drift_20d"])


# ------------------------------------------------------------------ #
#  surprise_vs_history                                                #
# ------------------------------------------------------------------ #


class TestSurpriseVsHistory:
    def test_z_score_calculation(self) -> None:
        # Latest surprise = 10, trailing = [2, 4, 6] => mean=4, std=2
        # z = (10 - 4) / 2 = 3.0
        history = _make_history(
            ["2024-01-15", "2023-10-15", "2023-07-15", "2023-04-15"],
            surprises=[10.0, 2.0, 4.0, 6.0],
        )
        prices = _make_prices("2024-01-02", 40)

        result = EarningsFetcher.compute_earnings_event_signals(
            history, prices, as_of=date(2024, 2, 1)
        )
        assert result["surprise_vs_history"] == pytest.approx(3.0, rel=1e-6)

    def test_single_trailing_surprise_uses_std_of_one(self) -> None:
        # Only 2 entries: latest=10, trailing=[4]. len(trailing)==1 => std forced to 1.0.
        # z = (10 - 4) / 1.0 = 6.0
        history = _make_history(
            ["2024-01-15", "2023-10-15"],
            surprises=[10.0, 4.0],
        )
        prices = _make_prices("2024-01-02", 40)

        result = EarningsFetcher.compute_earnings_event_signals(
            history, prices, as_of=date(2024, 2, 1)
        )
        assert result["surprise_vs_history"] == pytest.approx(6.0, rel=1e-6)

    def test_only_one_entry_returns_nan(self) -> None:
        # Only 1 surprise total => len(surprises) < 2, z-score not computed.
        history = _make_history(["2024-01-15"], surprises=[5.0])
        prices = _make_prices("2024-01-02", 40)

        result = EarningsFetcher.compute_earnings_event_signals(
            history, prices, as_of=date(2024, 2, 1)
        )
        assert np.isnan(result["surprise_vs_history"])


# ------------------------------------------------------------------ #
#  as_of=None with drift features                                     #
# ------------------------------------------------------------------ #


class TestAsOfNone:
    def test_as_of_none_still_computes_drifts(self) -> None:
        prices = _make_prices("2024-01-02", 40, base=100.0, step=1.0)
        history = _make_history(
            ["2024-01-15", "2023-10-15", "2023-07-15"],
            surprises=[8.0, 2.0, 4.0],
        )

        result = EarningsFetcher.compute_earnings_event_signals(history, prices, as_of=None)

        assert np.isnan(result["days_since_earnings"])
        assert not np.isnan(result["earnings_drift_5d"])
        assert not np.isnan(result["earnings_drift_20d"])
        assert not np.isnan(result["surprise_vs_history"])
