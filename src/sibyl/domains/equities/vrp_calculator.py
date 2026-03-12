"""Variance Risk Premium (VRP) calculator for SPY/S&P 500.

Implements VRP = Implied Volatility (VIX) - Realized Volatility (SPY).
A positive, elevated VRP indicates the market is paying a premium for
volatility protection — the theoretical edge for put sellers.

Academic basis:
    Ilmanen (2011) "Expected Returns" — VRP documentation and persistence.
    Israelov & Nielsen (2015) — VRP decomposition into systematic components.
    ERN (earlyretirementnow.com) — 10-year live track record of VRP harvesting.

Usage::

    calc = VRPCalculator(lookback_days=21)
    state = calc.compute_vrp(vix_level=18.5, spy_prices=spy_df)
    print(f"VRP: {state.vrp:.2f} vol pts, fat premium: {state.is_premium_fat}")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VRPState:
    """Point-in-time snapshot of the Variance Risk Premium.

    All volatility figures are in annualised vol points (same scale as VIX).

    Attributes:
        vrp: Variance risk premium = VIX - realized_vol (vol points).
            Positive means implied vol exceeds realised — sellers collect premium.
        vix: Current VIX level (CBOE implied vol, annualised, in vol points).
        realized_vol: Lookback-day annualised realised vol of SPY (vol points).
        vrp_percentile: Historical rank of current VRP in [0, 1].
            Based on the rolling history available at computation time.
            Returns 0.5 when < 2 VRP observations are available.
        is_premium_fat: True when VRP > 4 vol points (historically average).
            Based on Israelov & Nielsen (2015) long-run VRP decomposition.
    """

    vrp: float
    vix: float
    realized_vol: float
    vrp_percentile: float
    is_premium_fat: bool


class VRPCalculator:
    """Compute Variance Risk Premium from VIX and SPY price series.

    VRP = VIX_t - RealizedVol_t

    where RealizedVol_t = std(log_returns[-lookback_days:]) * sqrt(252) * 100

    The multiplication by 100 scales realized vol into the same vol-point
    units as VIX (VIX = 20 means 20 vol points = 20% annualised implied vol).

    Parameters:
        lookback_days: Rolling window for realized vol estimation.
            21 trading days ≈ 1 calendar month; the standard window in the
            VRP literature (Bollerslev, Tauchen & Zhou 2009).
    """

    _FAT_PREMIUM_THRESHOLD: float = 4.0  # vol points; Israelov & Nielsen (2015)

    def __init__(
        self,
        lookback_days: int = 21,
        *,
        use_mean_reversion_correction: bool = False,
        long_run_window: int = 252,
        mean_reversion_weight: float = 0.3,
        quartile_window: int = 90,
    ) -> None:
        if lookback_days < 2:
            raise ValueError(f"lookback_days must be >= 2, got {lookback_days}")
        self.lookback_days = lookback_days
        self._use_mr_correction = use_mean_reversion_correction
        self._long_run_window = long_run_window
        self._mr_weight = mean_reversion_weight
        self._quartile_window = quartile_window

    # ------------------------------------------------------------------
    # Core computation
    # ------------------------------------------------------------------

    def compute_vrp(self, vix_level: float, spy_prices: pd.DataFrame) -> VRPState:
        """Compute a point-in-time VRP state from the current VIX and SPY prices.

        Args:
            vix_level: Current VIX level in vol points (e.g. 18.5).
            spy_prices: DataFrame with a 'close' column (or the first numeric
                column is used as close prices). Must contain at least
                ``lookback_days + 1`` rows to compute daily log returns.

        Returns:
            VRPState with all fields populated.  If insufficient price data
            is available, realized_vol=0 and vrp_percentile=0.5.
        """
        realized_vol = self._realized_vol_from_df(spy_prices)

        # Mean-reversion RV correction (Item 1.3): blend short-term and long-run RV
        if self._use_mr_correction:
            realized_vol = self._realized_vol_corrected(spy_prices, realized_vol)

        vrp = vix_level - realized_vol

        # Quartile-based percentile (Item 1.2)
        vrp_history = self._vrp_history_from_prices(vix_level, spy_prices)
        vrp_percentile = self._compute_quartile_percentile(vrp, vrp_history)

        state = VRPState(
            vrp=vrp,
            vix=vix_level,
            realized_vol=realized_vol,
            vrp_percentile=vrp_percentile,
            is_premium_fat=vrp > self._FAT_PREMIUM_THRESHOLD,
        )
        logger.debug(
            "VRP state: vrp=%.2f vix=%.2f rvol=%.2f pct=%.2f fat=%s",
            vrp,
            vix_level,
            realized_vol,
            vrp_percentile,
            state.is_premium_fat,
        )
        return state

    # ------------------------------------------------------------------
    # History / backtesting
    # ------------------------------------------------------------------

    def compute_vrp_history(
        self,
        vix_series: pd.Series,
        spy_prices: pd.DataFrame,
    ) -> pd.DataFrame:
        """Compute a time series of VRP for backtesting.

        Rolling-window realized vol is computed for each date in ``vix_series``.
        Dates with insufficient price history are dropped.

        Args:
            vix_series: Time-indexed Series of daily VIX closes.
                The index must be comparable to ``spy_prices``'s index.
            spy_prices: DataFrame with a 'close' column of SPY daily closes.
                Must share enough index overlap with ``vix_series``.

        Returns:
            DataFrame with columns: ``date``, ``vrp``, ``vix``, ``realized_vol``.
            Rows are sorted ascending by date.
        """
        close = self._get_close(spy_prices)
        log_returns = np.log(close / close.shift(1))

        records: list[dict] = []
        for date_idx, vix_val in vix_series.items():
            if pd.isna(vix_val):
                continue
            # Align: find SPY data at or before this date
            if hasattr(close.index, "tz") and close.index.tz is not None:
                ts = pd.Timestamp(date_idx)
                if ts.tzinfo is None:
                    ts = ts.tz_localize(close.index.tz)
            else:
                ts = pd.Timestamp(date_idx)
                if hasattr(ts, "tzinfo") and ts.tzinfo is not None:
                    ts = ts.tz_localize(None)

            window_returns = log_returns[log_returns.index <= ts].dropna()
            if len(window_returns) < self.lookback_days:
                continue

            rv = float(window_returns.iloc[-self.lookback_days :].std() * np.sqrt(252) * 100)
            vrp = float(vix_val) - rv
            records.append(
                {
                    "date": date_idx,
                    "vrp": vrp,
                    "vix": float(vix_val),
                    "realized_vol": rv,
                }
            )

        if not records:
            return pd.DataFrame(columns=["date", "vrp", "vix", "realized_vol"])

        df = pd.DataFrame(records).sort_values("date").reset_index(drop=True)
        logger.debug(
            "VRP history computed: %d rows, vrp mean=%.2f std=%.2f",
            len(df),
            df["vrp"].mean(),
            df["vrp"].std(),
        )
        return df

    # ------------------------------------------------------------------
    # Convenience constructor from MacroDataProvider output
    # ------------------------------------------------------------------

    @staticmethod
    def from_macro_provider(
        macro: dict[str, pd.DataFrame],
        spy_prices: pd.DataFrame,
        as_of: datetime,
    ) -> VRPState | None:
        """Compute VRP from MacroDataProvider output.

        Convenience wrapper that reads VIX from the ``macro["VIXCLS"]``
        DataFrame (as produced by :class:`MacroDataProvider`) and delegates
        to :meth:`compute_vrp`.

        Args:
            macro: Dict mapping series_id → DataFrame, as returned by
                ``MacroDataProvider.load()``.  Must contain ``"VIXCLS"``.
            spy_prices: DataFrame with SPY daily closes (column ``"close"``
                or first numeric column).
            as_of: Reference timestamp.  Only SPY data on or before this
                date is used; VIX is the last reading at or before ``as_of``.

        Returns:
            VRPState if VIX data and sufficient SPY price history are
            available; ``None`` otherwise.
        """
        vix_df = macro.get("VIXCLS")
        if vix_df is None or vix_df.empty:
            logger.warning("VIXCLS not found in macro dict — cannot compute VRP")
            return None

        # Normalise column names
        df = vix_df.copy()
        df.columns = [c.lower() for c in df.columns]
        ts_col = "timestamp" if "timestamp" in df.columns else df.columns[0]
        val_col = "value" if "value" in df.columns else df.columns[-1]

        ts = pd.Timestamp(as_of)
        # Handle timezone alignment
        if hasattr(df[ts_col].dtype, "tz") or str(df[ts_col].dtype).startswith("datetime"):
            df[ts_col] = pd.to_datetime(df[ts_col])
            if df[ts_col].dt.tz is not None:
                if ts.tzinfo is None:
                    ts = ts.tz_localize(df[ts_col].dt.tz)
            elif ts.tzinfo is not None:
                ts = ts.tz_localize(None)

        recent = df[df[ts_col] <= ts]
        if recent.empty:
            logger.warning("No VIX data at or before %s", as_of)
            return None

        vix_level = float(recent[val_col].iloc[-1])
        if np.isnan(vix_level):
            logger.warning("VIX value is NaN at %s", as_of)
            return None

        # Filter SPY prices to as_of
        close = VRPCalculator._get_close(spy_prices)
        close_ts = pd.Timestamp(as_of)
        # Timezone alignment for spy prices
        if close.index.tz is not None:
            if close_ts.tzinfo is None:
                close_ts = close_ts.tz_localize(close.index.tz)
        elif close_ts.tzinfo is not None:
            close_ts = close_ts.tz_localize(None)

        filtered_close = close[close.index <= close_ts]
        if filtered_close.empty:
            logger.warning("No SPY price data at or before %s", as_of)
            return None

        filtered_df = spy_prices.copy()
        # Re-filter to as_of
        try:
            filtered_df = filtered_df[filtered_df.index <= close_ts]
        except Exception:
            pass

        calc = VRPCalculator()
        return calc.compute_vrp(vix_level=vix_level, spy_prices=filtered_df)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _realized_vol_from_df(self, spy_prices: pd.DataFrame) -> float:
        """Compute annualised realized vol from the trailing lookback_days.

        Returns 0.0 if insufficient data.
        """
        close = self._get_close(spy_prices)
        log_returns = np.log(close / close.shift(1)).dropna()
        if len(log_returns) < self.lookback_days:
            logger.debug(
                "Insufficient SPY data for realized vol: need %d, got %d",
                self.lookback_days,
                len(log_returns),
            )
            return 0.0
        window = log_returns.iloc[-self.lookback_days :]
        return float(window.std() * np.sqrt(252) * 100)

    def _vrp_history_from_prices(self, vix_level: float, spy_prices: pd.DataFrame) -> np.ndarray:
        """Build a simple VRP history by computing rolling RV over all available data.

        Uses the most recent VIX level as a proxy for the full history (this is
        only used for percentile ranking of the current VRP, not for backtesting).
        For proper backtesting use :meth:`compute_vrp_history` with a VIX series.
        """
        close = self._get_close(spy_prices)
        log_returns = np.log(close / close.shift(1)).dropna()
        if len(log_returns) < self.lookback_days + 1:
            return np.array([vix_level - 0.0])  # single data point

        vrp_values: list[float] = []
        for i in range(self.lookback_days, len(log_returns) + 1):
            window = log_returns.iloc[i - self.lookback_days : i]
            rv = float(window.std() * np.sqrt(252) * 100)
            vrp_values.append(vix_level - rv)

        return np.array(vrp_values)

    def _realized_vol_corrected(
        self,
        spy_prices: pd.DataFrame,
        short_term_rv: float,
    ) -> float:
        """Mean-reversion corrected realized vol (Item 1.3).

        RV_adj = (1 - mr_weight) * RV_realized + mr_weight * RV_longrun

        VRP literature shows realized vol mean-reverts. Using raw short-term
        RV overstates vol after spikes and understates after calm periods.
        Blending with the long-run (252-day) estimate corrects +42% of
        mean-reversion bias (Christensen & Prabhala 1998).
        """
        close = self._get_close(spy_prices)
        log_returns = np.log(close / close.shift(1)).dropna()

        if len(log_returns) < self._long_run_window:
            return short_term_rv

        long_run_rv = float(log_returns.iloc[-self._long_run_window :].std() * np.sqrt(252) * 100)
        corrected = (1.0 - self._mr_weight) * short_term_rv + self._mr_weight * long_run_rv
        logger.debug(
            "RV correction: short=%.2f long=%.2f adj=%.2f",
            short_term_rv,
            long_run_rv,
            corrected,
        )
        return corrected

    def _compute_quartile_percentile(self, vrp: float, history: np.ndarray) -> float:
        """Quartile-based interpolated percentile (Item 1.2).

        VRP is non-normal (fat tails, skew), so std-dev bands are misleading.
        Instead, compute quartile boundaries from a rolling window and
        interpolate the current VRP within the appropriate quartile range.

        Returns a value in [0, 1].  Returns 0.5 when < 2 observations.
        """
        if len(history) < 2:
            return 0.5

        # Use the most recent quartile_window observations
        if len(history) > self._quartile_window:
            recent = history[-self._quartile_window :]
        else:
            recent = history
        q25 = float(np.percentile(recent, 25))
        q50 = float(np.percentile(recent, 50))
        q75 = float(np.percentile(recent, 75))
        mn, mx = float(np.min(recent)), float(np.max(recent))

        # Interpolate within quartile bands
        if vrp <= mn:
            return 0.0
        elif vrp <= q25:
            return 0.25 * (vrp - mn) / max(q25 - mn, 1e-9)
        elif vrp <= q50:
            return 0.25 + 0.25 * (vrp - q25) / max(q50 - q25, 1e-9)
        elif vrp <= q75:
            return 0.50 + 0.25 * (vrp - q50) / max(q75 - q50, 1e-9)
        elif vrp <= mx:
            return 0.75 + 0.25 * (vrp - q75) / max(mx - q75, 1e-9)
        else:
            return 1.0

    @staticmethod
    def _compute_percentile(vrp: float, history: np.ndarray) -> float:
        """Compute where ``vrp`` falls in the empirical distribution of ``history``.

        Returns a value in [0, 1].  Returns 0.5 (neutral) when < 2 observations.

        Note: Kept for backward compatibility; ``_compute_quartile_percentile``
        is now used by default in ``compute_vrp()``.
        """
        if len(history) < 2:
            return 0.5
        pct = float(np.mean(history <= vrp))
        return max(0.0, min(1.0, pct))

    @staticmethod
    def _get_close(spy_prices: pd.DataFrame) -> pd.Series:
        """Extract the close price series from a DataFrame.

        Tries 'close' first, then 'Close', then the first numeric column.
        """
        if "close" in spy_prices.columns:
            return spy_prices["close"].astype(float)
        if "Close" in spy_prices.columns:
            return spy_prices["Close"].astype(float)
        # Fall back to first numeric column
        numeric_cols = spy_prices.select_dtypes(include=[np.number]).columns
        if len(numeric_cols) == 0:
            raise ValueError("spy_prices has no numeric columns")
        return spy_prices[numeric_cols[0]].astype(float)
