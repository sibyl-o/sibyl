"""Festina shadow-portfolio synthetic P&L.

The audit (2026-05-21) found that Festina ships verdicts (`festina_runs`
+ `festina_shadow_positions`) and an IC trend (`festina_composite_stats`)
but no NAV ledger. "Is Festina profitable?" was unanswerable.

This module closes that loop. Given a `festina_runs` row's `scores` map,
build a long-only $100k notional book of the top-half-by-composite
tickers, equal-weighted, with a short SPY hedge sized to long notional.
Forward-mark at `run_at + horizon_days` using ``excess_forward_return``
— the same helper the IC backtest uses, so composite IC and shadow P&L
share their math.

A single ``compute_shadow_pnl`` row inserts into ``festina_shadow_equity``
(migration 022). Operator-visible answer: cumulative NAV minus benchmark
NAV over the soak window.

Why long-only top-half (vs long-short top/bottom):
* Festina's verdict ladder is HOLD/WATCH/TRIM/EXIT — semantically a
  reduce-don't-flip-short discipline. Long-only honors that.
* Hedge ratio matches operator practice: equal $$ short SPY against long
  exposure approximates "be long the names, not the market."

The hedge ratio is a simple notional-match (β=1). A future revision can
replace it with per-ticker β if the dashboard finds it materially
distorts excess-return attribution.
"""

from __future__ import annotations

import logging
import statistics
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sibyl.trading.festina.forward_returns import excess_forward_return

logger = logging.getLogger(__name__)

DEFAULT_NOTIONAL_CENTS = 10_000_000  # $100,000


class _PriceStore(Protocol):
    def load_prices(self, ticker: str) -> Any: ...


@dataclass(frozen=True)
class ShadowEquityRow:
    """One row destined for ``festina_shadow_equity``.

    ``nav_cents`` is the synthetic portfolio's NAV at T+horizon
    *including* the short SPY hedge. ``long_pnl_cents`` is the
    arithmetic P&L of the long book alone. ``excess_pnl_cents`` is the
    long minus the hedge — i.e. "P&L above benchmark," the metric that
    answers _profitable?_.
    """

    run_id: int
    run_at: datetime
    horizon_days: int
    benchmark: str
    nav_cents: int
    long_pnl_cents: int
    excess_pnl_cents: int
    n_positions: int


def compute_shadow_pnl(
    *,
    run_id: int,
    run_at: datetime,
    scores_by_ticker: dict[str, dict[str, Any]],
    store: _PriceStore,
    horizon_days: int = 90,
    benchmark: str = "SPY",
    notional_cents: int = DEFAULT_NOTIONAL_CENTS,
    max_slippage_days: int = 5,
    top_fraction: float = 0.5,
) -> ShadowEquityRow | None:
    """Synthesize one shadow-portfolio NAV row for the given run.

    Args:
        run_id: PK from ``festina_runs``.
        run_at: ``festina_runs.run_at`` — the "T" anchor.
        scores_by_ticker: ``festina_runs.scores`` map. Each value must
            include a ``composite`` float. Tickers with missing composite
            are skipped.
        store: ``EquityDataStore``-shaped price source. Must have SPY
            history for the hedge leg.
        horizon_days: Forward-return horizon (default 90, matches IC
            backtest default).
        benchmark: Hedge / excess-return reference (default SPY).
        notional_cents: Long-side gross notional. Hedge is sized equal
            to long notional, so net gross exposure = 2× notional.
        max_slippage_days: Trading-day snap tolerance.
        top_fraction: Keep top N fraction of tickers ranked by composite.

    Returns:
        A ``ShadowEquityRow`` or None when no usable forward returns
        exist (cohort too small, T+H past data end). Cohort-empty rows
        are not inserted — composite IC's "empty cohort" path is for
        IC math, where zero rows are still informative (no signal); for
        NAV, zero rows means "couldn't mark the book," which we drop.
    """
    if horizon_days <= 0:
        raise ValueError(f"horizon_days must be positive, got {horizon_days}")
    if not 0.0 < top_fraction <= 1.0:
        raise ValueError(f"top_fraction must be in (0, 1], got {top_fraction}")

    # Rank tickers by composite descending, take top fraction.
    composites: list[tuple[str, float]] = []
    for ticker, score_dict in scores_by_ticker.items():
        composite = score_dict.get("composite")
        if composite is None:
            continue
        composites.append((ticker, float(composite)))
    if not composites:
        return None

    composites.sort(key=lambda pair: pair[1], reverse=True)
    cutoff = max(1, int(round(len(composites) * top_fraction)))
    longs = composites[:cutoff]

    # Compute per-ticker forward return vs benchmark. The hedge math
    # collapses to:  long_pnl  = mean(stock_return) × long_notional
    #                hedge_pnl = -1 × mean(bench_return) × long_notional
    #                excess    = long_pnl + hedge_pnl
    # We pull stock_return + bench_return separately so the dashboard
    # can show both legs.
    long_returns: list[float] = []
    bench_returns: list[float] = []
    bench_return_anchor: float | None = None

    for ticker, _composite in longs:
        excess = excess_forward_return(
            store,
            ticker,
            benchmark,
            run_at,
            horizon_days,
            max_slippage_days=max_slippage_days,
        )
        if excess is None:
            continue
        # excess = stock_return - bench_return. We need stock_return
        # alone for long_pnl, and bench_return once for the hedge.
        # Recompute bench_return from a single SPY pull (cheaper than
        # re-running excess_forward_return per ticker).
        if bench_return_anchor is None:
            spy_excess = excess_forward_return(
                store,
                benchmark,
                benchmark,
                run_at,
                horizon_days,
                max_slippage_days=max_slippage_days,
            )
            # benchmark-vs-itself excess is always 0; we actually want
            # bench_return = stock_return - excess where stock is bench.
            # The simpler path: load bench prices directly.
            bench_return_anchor = _compute_simple_return(
                store, benchmark, run_at, horizon_days, max_slippage_days
            )
            _ = spy_excess  # may be useful for debugging; unused here

        if bench_return_anchor is None:
            logger.debug(
                "shadow_pnl: bench %s has no return at T+%dd from %s",
                benchmark,
                horizon_days,
                run_at.isoformat(),
            )
            return None

        stock_return = excess + bench_return_anchor
        long_returns.append(stock_return)
        bench_returns.append(bench_return_anchor)

    if not long_returns:
        return None

    mean_long_return = statistics.fmean(long_returns)
    mean_bench_return = bench_returns[0]  # all rows share the same anchor

    long_pnl_cents = int(round(mean_long_return * notional_cents))
    hedge_pnl_cents = int(round(-mean_bench_return * notional_cents))
    excess_pnl_cents = long_pnl_cents + hedge_pnl_cents
    nav_cents = notional_cents + excess_pnl_cents

    return ShadowEquityRow(
        run_id=run_id,
        run_at=run_at,
        horizon_days=horizon_days,
        benchmark=benchmark,
        nav_cents=nav_cents,
        long_pnl_cents=long_pnl_cents,
        excess_pnl_cents=excess_pnl_cents,
        n_positions=len(long_returns),
    )


def write_shadow_pnl(rows: Iterable[ShadowEquityRow]) -> int:
    """Persist ShadowEquityRow batches to ``festina_shadow_equity``.

    Idempotent: PK ``(run_id, horizon_days, benchmark, snapshot_at)``
    ON CONFLICT DO NOTHING. The same (run, horizon, benchmark) tuple
    written twice doesn't double-count NAV.

    Returns the row count successfully inserted (excluding skipped
    duplicates).
    """
    rows = list(rows)
    if not rows:
        return 0
    from sibyl.db import SibylDatabase

    db = SibylDatabase()
    inserted = 0
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            for r in rows:
                cur.execute(
                    """
                    INSERT INTO festina_shadow_equity
                        (run_id, snapshot_at, horizon_days, benchmark,
                         nav_cents, long_pnl_cents, excess_pnl_cents, n_positions)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (run_id, horizon_days, benchmark, snapshot_at) DO NOTHING
                    """,
                    (
                        r.run_id,
                        _add_calendar_days(r.run_at, r.horizon_days),
                        r.horizon_days,
                        r.benchmark,
                        r.nav_cents,
                        r.long_pnl_cents,
                        r.excess_pnl_cents,
                        r.n_positions,
                    ),
                )
                inserted += cur.rowcount
        conn.commit()
    return inserted


def _compute_simple_return(
    store: _PriceStore,
    ticker: str,
    observed_at: datetime,
    horizon_days: int,
    max_slippage_days: int,
) -> float | None:
    """Plain T+H/T - 1 return for `ticker` (no benchmark subtraction).

    Mirrors the snap-forward logic of ``excess_forward_return`` so the
    SPY hedge return aligns to the same trading days as the long book.
    """
    from datetime import UTC, timedelta

    df = store.load_prices(ticker)
    if df is None or getattr(df, "empty", True):
        return None

    prices: dict[datetime, float] = {}
    for d, c in zip(df["date"], df["close"], strict=True):
        if hasattr(d, "to_pydatetime"):
            d = d.to_pydatetime()
        if d.tzinfo is None:
            d = d.replace(tzinfo=UTC)
        prices[datetime(d.year, d.month, d.day, tzinfo=UTC)] = float(c)

    from sibyl.trading.festina.nyse_calendar import normalize_to_session_close_utc

    t_target = normalize_to_session_close_utc(observed_at)
    t_plus_h = t_target + timedelta(days=horizon_days)

    def _snap(target: datetime) -> datetime | None:
        for offset in range(max_slippage_days + 1):
            cand = target + timedelta(days=offset)
            if cand in prices:
                return cand
        return None

    t = _snap(t_target)
    h = _snap(t_plus_h)
    if t is None or h is None:
        return None
    p_t = prices[t]
    if p_t <= 0:
        return None
    return prices[h] / p_t - 1.0


def _add_calendar_days(dt: datetime, days: int) -> datetime:
    from datetime import timedelta

    return dt + timedelta(days=days)
