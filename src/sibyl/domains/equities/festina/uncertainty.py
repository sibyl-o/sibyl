"""Per-name prediction-uncertainty widths for the Festina equities source.

The Festina ``ConvictionAllocator`` shrinks each name's effective conviction by
``1 / (1 + λ · uncertainty)`` (``allocator._effective_composite``). The plumbing
for a per-ticker uncertainty width is already complete end-to-end — the
``FileBackedSource`` reader consumes an optional ``uncertainty`` map and the
``ConvictionComposite`` blends it weight-and-decay across sources — but **no
producer ever wrote one**, so the column was permanently ``0.0`` and the ``λ``
lever inert. This module supplies the missing producer side for the primary
``equities_v7`` source.

It emits the cheapest defensible width: **EWMA annualized realized volatility**
of daily log returns, computed from the same point-in-time close panel the
scorer already has in hand. The thesis is signal-to-noise: a high-volatility
name has a noisier realized target, so a cross-sectional ranker's score for it
deserves less conviction. (A richer Bayesian ``posterior_std`` can replace this
later without touching any consumer — it is the *same* column.)

Width semantics: a non-negative float, larger ⇒ less certain ⇒ shrink more. The
strength is set entirely by ``uncertainty_penalty_lambda`` (config, default
``0`` ⇒ no shrink), which the operator chooses from an offline FestinaIC
backtest. Emitting this column is therefore **behaviour-neutral until λ>0**: at
the default the allocator ignores it and the composite-IC (which ranks on
magnitude, not uncertainty) is unchanged.
"""

from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import pandas as pd

# Daily closes → annualize a daily vol by √(trading days per year).
_TRADING_DAYS_PER_YEAR = 252


def ewma_annualized_vol(
    prices: pd.DataFrame,
    as_of: datetime | None = None,
    *,
    halflife_days: float = 30.0,
    min_observations: int = 20,
) -> float | None:
    """EWMA annualized realized volatility from a daily close panel.

    Uses the RiskMetrics zero-mean convention: an exponentially-weighted mean of
    squared daily log returns (half-life ``halflife_days`` observations) → daily
    σ → annualized by ``√252``. The zero-mean assumption is standard at a daily
    horizon and avoids injecting drift-estimation noise into a *width*.

    Args:
        prices: frame with ``date`` and ``close`` columns (the
            ``EquityDataStore.load_prices`` schema). Extra columns are ignored.
        as_of: point-in-time cutoff. Closes stamped *after* this instant are
            dropped before estimation, so a backtest/replay cannot peek ahead.
            ``None`` uses the whole panel (correct for live ``as_of = now``).
        halflife_days: EWMA half-life in observations (≈ trading days for a daily
            series). Matches ``EquitiesV7Source.halflife_days`` (30) so the width
            decays on the same timescale as the signal it qualifies.
        min_observations: minimum log-return count required to emit a width.

    Returns:
        A finite non-negative annualized vol, or ``None`` when there is too
        little point-in-time history (or the input is degenerate) to estimate
        one. ``None`` ⇒ the caller omits the ticker ⇒ the reader defaults it to
        ``0.0`` (no shrink), so a thin name is never *penalized* for thinness.
    """
    if prices is None or prices.empty or "close" not in prices.columns:
        return None

    frame = prices
    if as_of is not None and "date" in frame.columns:
        # PIT guard: never let a close stamped after the scoring instant enter
        # the estimate. For the live path (as_of = now) this is a no-op.
        dates = pd.to_datetime(frame["date"])
        cutoff = pd.Timestamp(as_of)
        # Reconcile tz-awareness before comparing: the store's `date` column is
        # tz-naive daily bars, but a live `as_of` is tz-aware (datetime.now(UTC)),
        # and pandas raises on a naive-vs-aware comparison. Normalize the cutoff
        # to the column's awareness (either direction).
        col_tz = getattr(dates.dt, "tz", None)
        if col_tz is not None and cutoff.tz is None:
            cutoff = cutoff.tz_localize(col_tz)
        elif col_tz is None and cutoff.tz is not None:
            cutoff = cutoff.tz_localize(None)
        frame = frame[dates <= cutoff]

    close = pd.to_numeric(frame["close"], errors="coerce").dropna()
    # Strictly-positive closes only: log returns are undefined at/through zero,
    # and a non-positive print is bad data, not a real price.
    close = close[close > 0.0]
    if len(close) < min_observations + 1:
        return None

    log_ret = np.log(close.to_numpy()[1:] / close.to_numpy()[:-1])
    log_ret = log_ret[np.isfinite(log_ret)]
    if len(log_ret) < min_observations:
        return None

    # EWMA of squared returns (zero-mean second moment) → daily variance.
    ew_var = pd.Series(log_ret**2).ewm(halflife=halflife_days).mean().iloc[-1]
    daily_vol = math.sqrt(max(float(ew_var), 0.0))
    ann_vol = daily_vol * math.sqrt(_TRADING_DAYS_PER_YEAR)

    if not math.isfinite(ann_vol) or ann_vol < 0.0:
        return None
    return ann_vol


def compute_uncertainty_widths(
    prices_by_ticker: dict[str, pd.DataFrame],
    as_of: datetime | None = None,
    *,
    halflife_days: float = 30.0,
    min_observations: int = 20,
) -> dict[str, float]:
    """Per-ticker EWMA-vol widths for the tickers with estimable history.

    Tickers whose width is ``None`` (insufficient / degenerate history) are
    *omitted*, not zero-filled — the reader already treats a missing entry as
    ``0.0`` (no shrink), and omission keeps the artifact honest about which
    names actually carry an uncertainty estimate.
    """
    widths: dict[str, float] = {}
    for ticker, prices in prices_by_ticker.items():
        width = ewma_annualized_vol(
            prices,
            as_of,
            halflife_days=halflife_days,
            min_observations=min_observations,
        )
        if width is not None:
            widths[ticker] = width
    return widths
