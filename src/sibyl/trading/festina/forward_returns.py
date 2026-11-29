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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# Market-close anchor for forward-return time alignment. The NYSE
# regular-session close is 16:00 America/New_York; intraday observations
# (before that hour) use the prior trading day's close as the T+0
# reference, while post-close observations use the same day's close.
# Without this anchor, a run at Tue 09:25 ET would pick Tuesday's
# (future, not-yet-known) close as T+0 → inflated forward returns.
_NY = ZoneInfo("America/New_York")
_MARKET_CLOSE_HOUR_ET = 16

# Calendar days a target date may snap forward to land on a bar.
MAX_SLIPPAGE_DAYS = 5


class _PriceStore(Protocol):
    """Structural type for the price-store argument.

    `EquityDataStore.load_prices(ticker)` returns a DataFrame with a
    `date` column and a `close` column. We only require those two — the
    full OHLCV isn't needed for excess-return math.
    """

    def load_prices(self, ticker: str) -> Any:  # pandas DataFrame at runtime
        ...


@dataclass(frozen=True)
class ForwardLegs:
    """The legs behind one excess return: the ticker's two bars and both returns.

    ``excess`` is exactly what :func:`excess_forward_return` returns; a caller
    that also needs the entry or exit close or the benchmark return (the shadow
    P&L sweep) reads them here instead of re-deriving the bars, so the prices it
    stores are the ones the excess was measured from.
    ``ticker_exit_close / ticker_entry_close - 1 == ticker_return``.
    """

    ticker_entry_close: float
    ticker_exit_close: float
    ticker_return: float
    benchmark_return: float
    # The ticker's T and T+H bar keys (UTC midnights, the store's convention).
    entry_bar: datetime
    exit_bar: datetime

    @property
    def excess(self) -> float:
        return self.ticker_return - self.benchmark_return


def excess_forward_return(
    store: _PriceStore,
    ticker: str,
    benchmark: str,
    observed_at: datetime,
    horizon_days: int,
    *,
    max_slippage_days: int = MAX_SLIPPAGE_DAYS,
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
    legs = forward_return_legs(
        store,
        ticker,
        benchmark,
        observed_at,
        horizon_days,
        max_slippage_days=max_slippage_days,
    )
    return None if legs is None else legs.excess


def forward_return_legs(
    store: _PriceStore,
    ticker: str,
    benchmark: str,
    observed_at: datetime,
    horizon_days: int,
    *,
    max_slippage_days: int = MAX_SLIPPAGE_DAYS,
) -> ForwardLegs | None:
    """:func:`excess_forward_return`'s computation, returning its legs.

    Same arguments, same bars, same None cases; the excess is
    ``ForwardLegs.excess``.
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

    t_target, t_plus_h_target = forward_window(observed_at, horizon_days)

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

    return ForwardLegs(
        ticker_entry_close=p_t_stock,
        ticker_exit_close=p_h_stock,
        ticker_return=p_h_stock / p_t_stock - 1.0,
        benchmark_return=p_h_bench / p_t_bench - 1.0,
        entry_bar=t_stock,
        exit_bar=h_stock,
    )


def forward_window(observed_at: datetime, horizon_days: int) -> tuple[datetime, datetime]:
    """The (T, T+H) bar keys :func:`excess_forward_return` snaps forward from.

    Both are UTC midnights in the price-store's key convention; a caller that
    must reason about the same bars (the maturity sweep's give-up, #2515) uses
    this rather than re-deriving them.
    """
    _require_tz_aware(observed_at)
    t_target = _normalize(observed_at)
    return t_target, t_target + timedelta(days=horizon_days)


def _require_tz_aware(dt: datetime) -> None:
    if dt.tzinfo is None:
        raise ValueError(f"observed_at must be timezone-aware, got {dt!r}")


def _normalize(dt: datetime) -> datetime:
    """Anchor to the most recent completed market close.

    Historical runs can have hourly `recorded_at` (e.g. a backfill that
    loaded settlement timestamps). The original implementation snapped
    to UTC midnight of the same calendar day, which is a subtle
    forward-looking leak: a run at Tue 09:25 ET would match Tuesday's
    close bar (UTC midnight 2026-04-15) — a price that did not yet
    exist at observation time. Forward returns computed against a
    "T+0 = future close" baseline silently inflate IC IR estimates.

    May 2 audit P1.10 follow-up: now uses
    ``nyse_calendar.normalize_to_session_close_utc`` which models full
    NYSE holidays and half-day closes (13:00 ET) for 2024-2027. This
    closes the ~9 days/year edge cases the prior implementation
    acknowledged. See ``nyse_calendar.py`` for the calendar table and
    update protocol.
    """
    from sibyl.trading.festina.nyse_calendar import normalize_to_session_close_utc

    return normalize_to_session_close_utc(dt)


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
