"""Unit tests for Festina shadow synthetic P&L (migration 022).

The shadow_pnl module synthesizes a long-only top-half book of composite
recommendations, hedges with notional-matched short SPY, and forward-marks
at T+horizon using ``excess_forward_return``. These tests pin the math
on small hand-rolled cohorts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from sibyl.trading.festina.shadow_pnl import (
    DEFAULT_NOTIONAL_CENTS,
    compute_shadow_pnl,
)

UTC_ANCHOR = datetime(2026, 1, 15, 21, 30, 0, tzinfo=UTC)


class _FakeStore:
    def __init__(self, price_frames: dict[str, pd.DataFrame]) -> None:
        self._frames = price_frames

    def load_prices(self, ticker: str):
        return self._frames.get(ticker)


def _daily_df(start: datetime, closes: list[float]) -> pd.DataFrame:
    dates = [start + timedelta(days=i) for i in range(len(closes))]
    return pd.DataFrame({"date": dates, "close": closes})


def test_long_outperforms_benchmark_marks_profitable() -> None:
    # AAPL +10%, MSFT +20% — both in top-half. SPY flat.
    # mean long return = 15%. hedge return = 0%. Excess P&L = +15% × $100k.
    stock_aapl = _daily_df(UTC_ANCHOR, [100.0] * 5 + [110.0] * 5)
    stock_msft = _daily_df(UTC_ANCHOR, [100.0] * 5 + [120.0] * 5)
    spy = _daily_df(UTC_ANCHOR, [400.0] * 10)
    store = _FakeStore({"AAPL": stock_aapl, "MSFT": stock_msft, "SPY": spy})

    scores = {
        "AAPL": {"composite": 0.8},
        "MSFT": {"composite": 0.9},
    }
    row = compute_shadow_pnl(
        run_id=1,
        run_at=UTC_ANCHOR,
        scores_by_ticker=scores,
        store=store,
        horizon_days=5,
        notional_cents=DEFAULT_NOTIONAL_CENTS,
        top_fraction=1.0,  # keep both
    )
    assert row is not None
    assert row.n_positions == 2
    # mean(+10%, +20%) = +15% of $100k = +$15,000 = 1,500,000 cents
    assert row.long_pnl_cents == pytest.approx(1_500_000, rel=1e-3)
    # SPY flat → hedge return 0
    assert abs(row.excess_pnl_cents - row.long_pnl_cents) < 10
    assert row.nav_cents > DEFAULT_NOTIONAL_CENTS


def test_long_underperforms_marks_unprofitable() -> None:
    # AAPL -5%, MSFT -5%. SPY +5%. mean long = -5%, hedge = -5%
    # Excess = long - bench = -10% × $100k = -$10,000.
    stock = _daily_df(UTC_ANCHOR, [100.0] * 5 + [95.0] * 5)
    spy = _daily_df(UTC_ANCHOR, [100.0] * 5 + [105.0] * 5)
    store = _FakeStore({"AAPL": stock, "MSFT": stock, "SPY": spy})

    scores = {"AAPL": {"composite": 0.7}, "MSFT": {"composite": 0.6}}
    row = compute_shadow_pnl(
        run_id=2,
        run_at=UTC_ANCHOR,
        scores_by_ticker=scores,
        store=store,
        horizon_days=5,
        top_fraction=1.0,
    )
    assert row is not None
    assert row.long_pnl_cents == pytest.approx(-500_000, rel=1e-3)
    # bench is +5% → hedge_pnl = -5% × notional = -500_000
    assert row.excess_pnl_cents == pytest.approx(-1_000_000, rel=1e-3)
    assert row.nav_cents < DEFAULT_NOTIONAL_CENTS


def test_top_fraction_filters_to_high_conviction_only() -> None:
    # 4 tickers, top_fraction=0.5 → keep top 2 by composite (NVDA, AAPL).
    # NVDA +30%, AAPL +20% (kept). TSLA -10%, F flat (dropped).
    nvda = _daily_df(UTC_ANCHOR, [100.0] * 5 + [130.0] * 5)
    aapl = _daily_df(UTC_ANCHOR, [100.0] * 5 + [120.0] * 5)
    tsla = _daily_df(UTC_ANCHOR, [100.0] * 5 + [90.0] * 5)
    f = _daily_df(UTC_ANCHOR, [10.0] * 10)
    spy = _daily_df(UTC_ANCHOR, [400.0] * 10)
    store = _FakeStore({"NVDA": nvda, "AAPL": aapl, "TSLA": tsla, "F": f, "SPY": spy})

    scores = {
        "NVDA": {"composite": 0.9},
        "AAPL": {"composite": 0.7},
        "TSLA": {"composite": 0.3},
        "F": {"composite": 0.1},
    }
    row = compute_shadow_pnl(
        run_id=3,
        run_at=UTC_ANCHOR,
        scores_by_ticker=scores,
        store=store,
        horizon_days=5,
        top_fraction=0.5,
    )
    assert row is not None
    assert row.n_positions == 2  # only the top 2 made it
    # mean(+30%, +20%) = +25% of $100k = +$25,000 long P&L
    assert row.long_pnl_cents == pytest.approx(2_500_000, rel=1e-3)


def test_empty_cohort_returns_none() -> None:
    spy = _daily_df(UTC_ANCHOR, [400.0] * 10)
    store = _FakeStore({"SPY": spy})
    # No ticker has a composite score.
    row = compute_shadow_pnl(
        run_id=4,
        run_at=UTC_ANCHOR,
        scores_by_ticker={},
        store=store,
        horizon_days=5,
    )
    assert row is None


def test_all_tickers_missing_price_returns_none() -> None:
    spy = _daily_df(UTC_ANCHOR, [400.0] * 10)
    store = _FakeStore({"SPY": spy})
    # GME has a composite but no prices — entire long book empty.
    row = compute_shadow_pnl(
        run_id=5,
        run_at=UTC_ANCHOR,
        scores_by_ticker={"GME": {"composite": 0.9}},
        store=store,
        horizon_days=5,
        top_fraction=1.0,
    )
    assert row is None


def test_horizon_zero_rejected() -> None:
    store = _FakeStore({})
    with pytest.raises(ValueError, match="horizon_days must be positive"):
        compute_shadow_pnl(
            run_id=6,
            run_at=UTC_ANCHOR,
            scores_by_ticker={"AAPL": {"composite": 0.5}},
            store=store,
            horizon_days=0,
        )


def test_top_fraction_out_of_range_rejected() -> None:
    store = _FakeStore({})
    with pytest.raises(ValueError, match="top_fraction must be in"):
        compute_shadow_pnl(
            run_id=7,
            run_at=UTC_ANCHOR,
            scores_by_ticker={"AAPL": {"composite": 0.5}},
            store=store,
            horizon_days=5,
            top_fraction=0.0,
        )
    with pytest.raises(ValueError, match="top_fraction must be in"):
        compute_shadow_pnl(
            run_id=8,
            run_at=UTC_ANCHOR,
            scores_by_ticker={"AAPL": {"composite": 0.5}},
            store=store,
            horizon_days=5,
            top_fraction=1.5,
        )
