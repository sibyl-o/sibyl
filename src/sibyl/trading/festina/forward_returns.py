"""Forward-return computation for Festina autofit backfill.

One helper: `excess_forward_return` — given a historical observation
date and a ticker, compute the T+horizon excess return vs a benchmark
(SPY by default). Handles trading-day alignment, weekend/holiday
snap-forward, delisted tickers, and too-short price histories.

Why this lives here rather than in `src/sibyl/domains/equities/`:
- Festina-layer concern (used by backfill + composite-backtest)
- No domain-plugin coupling; just takes a price-data source
- `sector_trainer.py:344-352` has an inline 21-day precedent but is
  untyped, single-use, and assumes pre-loaded SPY — not reusable
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Protocol

logger = logging.getLogger(__name__)


class _PriceStore(Protocol):
    """Structural type for the price-store argument.

    `EquityDataStore.load_prices(ticker)` returns a DataFrame with a
    `date` column and a `close` column. We only require those two — the
    full OHLCV isn't needed for excess-return math.
    """

    def load_prices(self, ticker: str) -> object:  # pandas DataFrame at runtime
        ...


def excess_forward_return(
    store: _PriceStore,
    ticker: str,
    benchmark: str,
    observed_at: datetime,
    horizon_days: int,
    *,
    max_slippage_days: int = 5,
) -> float | None:
    """Compute T+horizon excess return of `ticker` vs `benchmark`.

    Args:
        store: Anything with `load_prices(ticker) -> DataFrame` returning
            a DataFrame with `date` (datetime) and `close` (float) columns.
            `EquityDataStore` is the canonical impl.
        ticker: The ticker whose forward return we're computing.
        benchmark: Ticker used as the excess-return reference. Typical: "SPY".
        observed_at: The "T" date. May be a weekend/holiday; we snap to the
            next trading day in both series.
        horizon_days: Calendar-day horizon. Forward-return is evaluated at
            `observed_at + horizon_days`, snapped forward to next trading
            day in both series.
        max_slippage_days: Upper bound on the trading-day snap. If more
            than this many calendar days must be skipped to land on a bar
            (e.g. delisted ticker, long suspension), return None. Prevents
            silently comparing a 90-day return to a 180-day one.

    Returns:
        Excess arithmetic return: `(ticker_close_T+H / ticker_close_T) -
        (benchmark_close_T+H / benchmark_close_T)`. None if any of the
        four prices are unavailable within the slippage tolerance.
    """
    if horizon_days <= 0:
        raise ValueError(f"horizon_days must be positive, got {horizon_days}")
    if max_slippage_days < 0:
        raise ValueError(f"max_slippage_days must be >= 0, got {max_slippage_days}")
    _require_tz_aware(observed_at)

    ticker_prices = _load_date_close(store, ticker)
    if ticker_prices is None or not ticker_prices:
        logger.debug("forward_return: %s has no price history", ticker)
        return None
    benchmark_prices = _load_date_close(store, benchmark)
    if benchmark_prices is None or not benchmark_prices:
        logger.debug("forward_return: benchmark %s has no price history", benchmark)
        return None

    t_target = _normalize(observed_at)
    t_plus_h_target = t_target + timedelta(days=horizon_days)

    # Snap both dates forward to the next trading bar in each series.
    t_stock = _snap_forward(ticker_prices, t_target, max_slippage_days)
    t_bench = _snap_forward(benchmark_prices, t_target, max_slippage_days)
    h_stock = _snap_forward(ticker_prices, t_plus_h_target, max_slippage_days)
    h_bench = _snap_forward(benchmark_prices, t_plus_h_target, max_slippage_days)

    if t_stock is None or t_bench is None or h_stock is None or h_bench is None:
        return None

    p_t_stock = ticker_prices[t_stock]
    p_h_stock = ticker_prices[h_stock]
    p_t_bench = benchmark_prices[t_bench]
    p_h_bench = benchmark_prices[h_bench]

    if p_t_stock <= 0 or p_t_bench <= 0:
        # Zero/negative close prices can't compute return. Shouldn't happen
        # with real data but guard so a single corrupt row doesn't crash.
        logger.warning(
            "forward_return: non-positive price at T for %s/%s: %.4f/%.4f",
            ticker,
            benchmark,
            p_t_stock,
            p_t_bench,
        )
        return None

    stock_return = p_h_stock / p_t_stock - 1.0
    bench_return = p_h_bench / p_t_bench - 1.0
    return stock_return - bench_return


def _require_tz_aware(dt: datetime) -> None:
    if dt.tzinfo is None:
        raise ValueError(f"observed_at must be timezone-aware, got {dt!r}")


def _normalize(dt: datetime) -> datetime:
    """Strip time-of-day — we operate at daily resolution.

    Historical runs can have hourly `recorded_at` (e.g. a backfill that
    loaded settlement timestamps). Rounding to midnight UTC collapses
    intra-day variation into a single cohort so the tracker's
    `_by_source_period` grouping fires correctly.
    """
    if dt.tzinfo != UTC:
        dt = dt.astimezone(UTC)
    return datetime(dt.year, dt.month, dt.day, tzinfo=UTC)


def _load_date_close(store: _PriceStore, ticker: str) -> dict[datetime, float] | None:
    """Return {normalized_date_utc: close} for all bars we have.

    None if the ticker has no price data.
    """
    df = store.load_prices(ticker)
    if df is None:
        return None
    # Duck-typed: caller is expected to pass a real pandas DataFrame at
    # runtime. Using getattr avoids a hard pandas dependency at import.
    if getattr(df, "empty", True):
        return None
    dates = df["date"]
    closes = df["close"]
    out: dict[datetime, float] = {}
    for d, c in zip(dates, closes, strict=True):
        if hasattr(d, "to_pydatetime"):
            d = d.to_pydatetime()
        if d.tzinfo is None:
            d = d.replace(tzinfo=UTC)
        normalized = datetime(d.year, d.month, d.day, tzinfo=UTC)
        out[normalized] = float(c)
    return out


def _snap_forward(
    prices: dict[datetime, float],
    target: datetime,
    max_slippage_days: int,
) -> datetime | None:
    """Find the first bar at or after `target`, within slippage tolerance.

    Scans up to `max_slippage_days` calendar days. None if no bar lands
    in the window (weekend at end of data, delisted ticker, long halt).
    """
    for offset in range(max_slippage_days + 1):
        candidate = target + timedelta(days=offset)
        if candidate in prices:
            return candidate
    return None
