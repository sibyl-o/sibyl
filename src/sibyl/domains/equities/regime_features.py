"""Market regime features for equities domain.

Fits HMMRegimeDetector on SPY daily returns and CorrelationRegimeDetector
on sector ETF returns to produce point-in-time regime features for the
equities feature extractor.

Features produced:
    regime_state        : 0 (bear), 1 (neutral), 2 (bull)
    regime_prob_bull    : posterior probability of bull state
    regime_prob_bear    : posterior probability of bear state
    regime_duration_days: consecutive days in current regime
    correlation_regime  : 0 (low), 1 (normal), 2 (high correlation)

All features are strictly point-in-time: the HMM is fit on the training
period and then used for online inference at each sample date.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

NAN = float("nan")

# SPDR sector ETF tickers for correlation regime
SECTOR_ETFS = [
    "XLB",
    "XLC",
    "XLE",
    "XLF",
    "XLI",
    "XLK",
    "XLP",
    "XLRE",
    "XLU",
    "XLV",
    "XLY",
]


class EquitiesRegimeFeatureProvider:
    """Computes regime features from SPY and sector ETF price data.

    Usage:
        provider = EquitiesRegimeFeatureProvider()
        provider.fit(spy_prices, sector_etf_dict, train_end_date)
        features = provider.compute_at_date(spy_prices, sector_etf_dict, dt)
    """

    def __init__(self) -> None:
        self._hmm: Any = None
        self._corr_detector: Any = None
        self._hmm_states: pd.Series | None = None  # date -> regime state
        self._fitted = False
        self._cache: dict[str, dict[str, float]] = {}  # date_str -> features

    def fit(
        self,
        spy_prices: pd.DataFrame,
        sector_etf_prices: dict[str, pd.DataFrame],
        train_end: datetime | None = None,
    ) -> EquitiesRegimeFeatureProvider:
        """Fit HMM and correlation regime detectors.

        Args:
            spy_prices: SPY OHLCV DataFrame with 'date' and 'close' columns.
            sector_etf_prices: Dict of ETF ticker -> OHLCV DataFrame.
            train_end: Optional cutoff date for training data.

        Returns:
            self for chaining.
        """
        try:
            from sibyl.learning.hmm_regime import HMMRegimeDetector
        except ImportError:
            logger.warning("hmmlearn not available, regime features will be NaN")
            return self

        # Filter to training period
        spy = spy_prices.sort_values("date").copy()
        if train_end is not None:
            spy = spy[spy["date"] <= train_end]

        if len(spy) < 60:
            logger.warning("Insufficient SPY data for HMM fit (%d rows)", len(spy))
            return self

        # Fit HMM on SPY
        try:
            self._hmm = HMMRegimeDetector(n_states=3)
            self._hmm.fit(spy["close"].values)
        except Exception:
            logger.warning("HMM fit failed", exc_info=True)
            self._hmm = None
            return self

        # Pre-compute state sequence for all SPY dates (for duration calc)
        try:
            full_spy = spy_prices.sort_values("date").copy()
            prices_arr = full_spy["close"].values
            if len(prices_arr) >= 8:
                self._hmm.predict(prices_arr)
                # Build per-date state series using rolling windows
                self._hmm_states = self._build_state_series(full_spy, prices_arr)
        except Exception:
            logger.debug("Pre-computing state series failed", exc_info=True)

        # Fit correlation regime detector on sector ETF returns
        try:
            from sibyl.learning.correlation_regime import (
                CorrelationRegimeDetector,
            )

            corr_series = self._compute_correlation_series(sector_etf_prices, train_end)
            if corr_series is not None and len(corr_series) >= 60:
                self._corr_detector = CorrelationRegimeDetector()
                self._corr_detector.fit(corr_series)
                # Feed full history into update buffer
                full_corr = self._compute_correlation_series(sector_etf_prices, None)
                if full_corr is not None:
                    for val in full_corr:
                        self._corr_detector.update(val)
        except Exception:
            logger.debug("Correlation regime fit failed", exc_info=True)

        self._fitted = True
        logger.info("Regime feature provider fitted")
        return self

    def compute_at_date(
        self,
        spy_prices: pd.DataFrame,
        sector_etf_prices: dict[str, pd.DataFrame],
        dt: datetime,
    ) -> dict[str, float]:
        """Compute regime features at a specific date (point-in-time).

        Args:
            spy_prices: Full SPY price DataFrame.
            sector_etf_prices: Dict of ETF ticker -> price DataFrame.
            dt: Point-in-time date.

        Returns:
            Dict of regime feature name -> value.
        """
        result: dict[str, float] = {
            "regime_state": NAN,
            "regime_prob_bull": NAN,
            "regime_prob_bear": NAN,
            "regime_duration_days": NAN,
            "correlation_regime": NAN,
        }

        if not self._fitted:
            return result

        # Cache: regime features are the same for all tickers on the same date
        cache_key = str(dt)[:10]
        if cache_key in self._cache:
            return self._cache[cache_key]

        # HMM regime from SPY
        if self._hmm is not None:
            try:
                spy = spy_prices.sort_values("date")
                spy_pit = spy[spy["date"] <= dt]
                if len(spy_pit) >= 8:
                    hmm_result = self._hmm.predict(spy_pit["close"].values)
                    result["regime_state"] = hmm_result.get("hmm_regime", NAN)
                    result["regime_prob_bull"] = hmm_result.get("hmm_bull_prob", NAN)
                    result["regime_prob_bear"] = hmm_result.get("hmm_bear_prob", NAN)
            except Exception:
                logger.debug("HMM predict failed at %s", dt, exc_info=True)

        # Regime duration
        if self._hmm_states is not None:
            try:
                # Normalize timezone for comparison
                idx = self._hmm_states.index
                dt_cmp = pd.Timestamp(dt)
                if idx.tz is None and dt_cmp.tzinfo is not None:
                    dt_cmp = dt_cmp.tz_localize(None)
                elif idx.tz is not None and dt_cmp.tzinfo is None:
                    dt_cmp = dt_cmp.tz_localize(idx.tz)

                states_pit = self._hmm_states[idx <= dt_cmp]
                if not states_pit.empty:
                    current = states_pit.iloc[-1]
                    # Count consecutive days with same state
                    duration = 0
                    for s in reversed(states_pit.values):
                        if s == current:
                            duration += 1
                        else:
                            break
                    result["regime_duration_days"] = float(duration)
            except Exception:
                pass

        # Correlation regime from sector ETFs
        if self._corr_detector is not None:
            try:
                corr_val = self._compute_correlation_at_date(sector_etf_prices, dt)
                if corr_val is not None and not np.isnan(corr_val):
                    self._corr_detector.update(corr_val)
                result["correlation_regime"] = float(self._corr_detector.predict())
            except Exception:
                logger.debug("Correlation regime predict failed at %s", dt, exc_info=True)

        self._cache[cache_key] = result
        return result

    # -- helpers --

    def _build_state_series(self, spy_df: pd.DataFrame, prices: np.ndarray) -> pd.Series:
        """Build date-indexed regime state series using single HMM pass.

        Uses the full price series to compute features once, then runs
        predict on the entire sequence to get the Viterbi path.
        """
        dates = spy_df["date"].values
        n = len(prices)

        if n < 8 or self._hmm is None or not self._hmm._fitted:
            return pd.Series([NAN] * n, index=dates)

        try:
            log_returns = np.diff(np.log(prices))
            rolling_vol = np.array(
                [
                    np.std(log_returns[max(0, i - 6) : i + 1]) * np.sqrt(365)
                    for i in range(len(log_returns))
                ]
            )
            X = np.column_stack([log_returns, rolling_vol])

            # Single pass: get Viterbi path for all states
            raw_states = self._hmm._model.predict(X)

            # Map raw HMM states to semantic states (0=bear, 1=neutral, 2=bull)
            state_order = self._hmm._state_order
            states = [NAN]  # First date has no return
            for raw in raw_states:
                states.append(float(state_order.index(int(raw))))

            return pd.Series(states, index=dates)
        except Exception:
            logger.debug("State series computation failed", exc_info=True)
            return pd.Series([NAN] * n, index=dates)

    def _compute_correlation_series(
        self,
        sector_etf_prices: dict[str, pd.DataFrame],
        end_date: datetime | None,
    ) -> np.ndarray | None:
        """Compute rolling mean absolute correlation series from sector ETFs."""
        # Collect daily returns for each ETF
        returns_dict: dict[str, pd.Series] = {}
        for etf in SECTOR_ETFS:
            if etf not in sector_etf_prices:
                continue
            df = sector_etf_prices[etf].sort_values("date")
            if end_date is not None:
                df = df[df["date"] <= end_date]
            if len(df) < 30:
                continue
            closes = df.set_index("date")["close"]
            returns_dict[etf] = closes.pct_change().dropna()

        if len(returns_dict) < 4:
            return None

        # Align all returns to common dates
        returns_df = pd.DataFrame(returns_dict).dropna()
        if len(returns_df) < 60:
            return None

        # Rolling 21-day mean absolute correlation
        window = 21
        corr_vals = []
        for i in range(window, len(returns_df)):
            chunk = returns_df.iloc[i - window : i]
            corr_mat = chunk.corr().values
            # Mean of absolute off-diagonal correlations
            n = len(corr_mat)
            off_diag = []
            for r in range(n):
                for c in range(r + 1, n):
                    off_diag.append(abs(corr_mat[r, c]))
            corr_vals.append(np.mean(off_diag) if off_diag else 0.5)

        return np.array(corr_vals)

    def _compute_correlation_at_date(
        self,
        sector_etf_prices: dict[str, pd.DataFrame],
        dt: datetime,
    ) -> float | None:
        """Compute mean absolute correlation at a specific date."""
        returns_dict: dict[str, pd.Series] = {}
        for etf in SECTOR_ETFS:
            if etf not in sector_etf_prices:
                continue
            df = sector_etf_prices[etf].sort_values("date")
            df = df[df["date"] <= dt]
            if len(df) < 22:
                continue
            closes = df.set_index("date")["close"]
            ret = closes.pct_change().dropna().tail(21)
            if len(ret) >= 15:
                returns_dict[etf] = ret

        if len(returns_dict) < 4:
            return None

        returns_df = pd.DataFrame(returns_dict).dropna()
        if len(returns_df) < 15:
            return None

        corr_mat = returns_df.corr().values
        n = len(corr_mat)
        off_diag = []
        for r in range(n):
            for c in range(r + 1, n):
                off_diag.append(abs(corr_mat[r, c]))
        return float(np.mean(off_diag)) if off_diag else None


def compute_earnings_season_intensity(as_of: datetime | pd.Timestamp) -> float:
    """Estimate earnings season intensity from calendar heuristics.

    Peak S&P 500 earnings reporting occurs in the 3-week windows
    starting ~2 weeks after quarter end:
        Jan 15 - Feb 7   (Q4 earnings)
        Apr 15 - May 7   (Q1 earnings)
        Jul 15 - Aug 7   (Q2 earnings)
        Oct 15 - Nov 7   (Q3 earnings)

    Returns a value in [0, 1] where >0.3 indicates peak earnings season.
    This is a deterministic calendar heuristic — no external data needed.

    Args:
        as_of: Current date.

    Returns:
        Intensity in [0, 1].
    """
    if hasattr(as_of, "month"):
        month = as_of.month
        day = as_of.day
    else:
        return 0.0

    # Peak windows: (month, start_day, end_day)
    peak_windows = [
        (1, 15, 31),
        (2, 1, 7),  # Q4 earnings
        (4, 15, 30),
        (5, 1, 7),  # Q1 earnings
        (7, 15, 31),
        (8, 1, 7),  # Q2 earnings
        (10, 15, 31),
        (11, 1, 7),  # Q3 earnings
    ]

    for m, d_start, d_end in peak_windows:
        if month == m and d_start <= day <= d_end:
            # In peak window — intensity based on position within window
            window_len = d_end - d_start + 1
            progress = (day - d_start) / window_len
            # Peak intensity in the middle of the window
            return float(0.5 + 0.5 * (1 - abs(2 * progress - 1)))

    # Check ramp-up (1 week before peak) and ramp-down (1 week after)
    ramp_windows = [
        (1, 8, 14),
        (2, 8, 14),  # Ramp up/down around Q4
        (4, 8, 14),
        (5, 8, 14),  # Ramp up/down around Q1
        (7, 8, 14),
        (8, 8, 14),  # Ramp up/down around Q2
        (10, 8, 14),
        (11, 8, 14),  # Ramp up/down around Q3
    ]

    for m, d_start, d_end in ramp_windows:
        if month == m and d_start <= day <= d_end:
            return 0.2

    return 0.0
