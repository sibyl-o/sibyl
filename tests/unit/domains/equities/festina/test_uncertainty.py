"""Unit tests for the Festina equities prediction-uncertainty widths."""

from __future__ import annotations

import math

import pandas as pd

from sibyl.domains.equities.festina.uncertainty import (
    _TRADING_DAYS_PER_YEAR,
    compute_uncertainty_widths,
    ewma_annualized_vol,
)


def _prices(daily_log_moves: list[float], start: str = "2024-01-01") -> pd.DataFrame:
    """Build a date+close frame from a sequence of daily log returns.

    close[0] = 100; close[i] = close[i-1] * exp(move_i), so
    log(close[i] / close[i-1]) == move_i exactly — letting tests assert on a
    known realized vol with no sampling noise.
    """
    close = [100.0]
    for move in daily_log_moves:
        close.append(close[-1] * math.exp(move))
    dates = pd.bdate_range(start=start, periods=len(close))
    return pd.DataFrame({"date": dates, "close": close})


def test_exact_annualization_of_constant_vol() -> None:
    # Alternating ±0.01 ⇒ every squared log return is exactly 1e-4 ⇒ the EWMA of
    # squared returns is 1e-4 regardless of half-life ⇒ daily σ = 0.01.
    prices = _prices([0.01, -0.01] * 30)  # 60 returns ≥ min_observations
    width = ewma_annualized_vol(prices)
    assert width is not None
    assert math.isclose(width, 0.01 * math.sqrt(_TRADING_DAYS_PER_YEAR), rel_tol=1e-9)


def test_monotonic_in_volatility() -> None:
    calm = ewma_annualized_vol(_prices([0.005, -0.005] * 30))
    wild = ewma_annualized_vol(_prices([0.03, -0.03] * 30))
    assert calm is not None and wild is not None
    assert wild > calm
    assert math.isclose(wild / calm, 0.03 / 0.005, rel_tol=1e-9)


def test_pit_cutoff_excludes_future_spike() -> None:
    # 60 calm days, then a single +40% jump the day AFTER the scoring instant.
    calm_moves = [0.005, -0.005] * 30
    prices = _prices(calm_moves + [0.34])  # last row is the spike
    as_of = prices["date"].iloc[-2]  # the instant before the spike row

    pit = ewma_annualized_vol(prices, as_of=as_of)
    leaky = ewma_annualized_vol(prices, as_of=None)  # whole panel incl. spike
    calm_only = ewma_annualized_vol(_prices(calm_moves))

    assert pit is not None and leaky is not None and calm_only is not None
    # PIT estimate matches the calm-only panel and ignores the future spike.
    assert math.isclose(pit, calm_only, rel_tol=1e-9)
    assert leaky > pit  # the leak would have inflated the width


def test_pit_handles_tzaware_as_of_against_naive_dates() -> None:
    # Regression: the production scorer passes as_of = datetime.now(UTC)
    # (tz-aware) while EquityDataStore `date` columns are tz-naive. A naive
    # comparison raises TypeError; the helper must reconcile and not crash.
    from datetime import UTC, datetime

    prices = _prices([0.01, -0.01] * 30)  # tz-naive dates
    tz_aware = datetime(2099, 1, 1, tzinfo=UTC)  # well after the panel
    width = ewma_annualized_vol(prices, as_of=tz_aware)
    assert width is not None
    assert math.isclose(width, 0.01 * math.sqrt(_TRADING_DAYS_PER_YEAR), rel_tol=1e-9)


def test_flat_series_is_zero_not_none() -> None:
    # A perfectly flat name has zero realized vol — a valid 0.0 width, not None.
    width = ewma_annualized_vol(_prices([0.0] * 40))
    assert width == 0.0


def test_insufficient_history_returns_none() -> None:
    assert ewma_annualized_vol(_prices([0.01, -0.01] * 3)) is None  # ~6 returns


def test_degenerate_inputs_return_none() -> None:
    assert ewma_annualized_vol(pd.DataFrame()) is None
    assert ewma_annualized_vol(pd.DataFrame({"date": [], "open": []})) is None
    assert ewma_annualized_vol(None) is None  # type: ignore[arg-type]


def test_nonpositive_closes_are_dropped() -> None:
    prices = _prices([0.01, -0.01] * 30)
    prices.loc[5, "close"] = 0.0  # bad print
    prices.loc[7, "close"] = -3.0  # bad print
    width = ewma_annualized_vol(prices)
    # Still produces a finite width from the surviving positive closes.
    assert width is not None and math.isfinite(width) and width >= 0.0


def test_batch_omits_unestimable_tickers() -> None:
    widths = compute_uncertainty_widths(
        {
            "GOOD": _prices([0.02, -0.02] * 30),
            "THIN": _prices([0.01, -0.01] * 2),  # too short
            "EMPTY": pd.DataFrame(),
        }
    )
    assert set(widths) == {"GOOD"}
    assert widths["GOOD"] > 0.0
