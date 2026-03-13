"""Intraday Body Size (IBS) mean reversion signal calculator.

IBS = (close - low) / (high - low) measures where the close falls within
the day's range. Low IBS (close near low) predicts a positive open-to-close
return on the following day — a well-documented mean reversion effect.

Academic basis:
    Cho (2012) — IBS as a short-term mean reversion indicator.
    Connors & Alvarez (2009) — Short-term trading strategies that work.

Usage::

    calc = IBSCalculator()
    signal = calc.compute_ibs(high=105.0, low=100.0, close=101.0)
    # 0.2 → close near low → buy signal

    batch = calc.compute_batch(ohlc_df)
    results = calc.backtest_ibs(ohlc_df)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IBSConfig:
    """Configuration for IBS signal generation.

    Attributes:
        lookback_days: Window for percentile ranking.
        low_threshold: Percentile below which IBS triggers a buy signal.
        high_threshold: Percentile above which IBS triggers a sell signal.
        smoothing_window: Span for EWM smoothing of raw IBS.
    """

    lookback_days: int = 252
    low_threshold: float = 0.2
    high_threshold: float = 0.8
    smoothing_window: int = 5


@dataclass
class IBSSignal:
    """Point-in-time IBS signal for a single ticker/date."""

    ticker: str
    date: str
    ibs_raw: float
    ibs_percentile: float
    signal: str  # "buy" | "sell" | "neutral"


class IBSCalculator:
    """Compute Intraday Body Size and generate mean reversion signals."""

    def __init__(self, config: IBSConfig | None = None) -> None:
        self._config = config or IBSConfig()

    def compute_ibs(self, high: float, low: float, close: float) -> float:
        """IBS = (close - low) / (high - low). Returns 0.5 if high == low."""
        if high == low:
            return 0.5
        return (close - low) / (high - low)

    def compute_batch(self, ohlc_df: pd.DataFrame) -> pd.DataFrame:
        """Add ibs_raw, ibs_smoothed, ibs_percentile columns to OHLC DataFrame.

        Expects columns: high, low, close.
        """
        df = ohlc_df.copy()
        rng = df["high"] - df["low"]
        df["ibs_raw"] = np.where(rng == 0, 0.5, (df["close"] - df["low"]) / rng)
        df["ibs_smoothed"] = (
            df["ibs_raw"].ewm(span=self._config.smoothing_window, adjust=False).mean()
        )
        df["ibs_percentile"] = (
            df["ibs_raw"]
            .rolling(window=self._config.lookback_days, min_periods=1)
            .rank(pct=True)
        )
        return df

    def generate_signal(
        self, ibs_raw: float, ibs_history: np.ndarray | list[float]
    ) -> str:
        """Return 'buy', 'sell', or 'neutral' based on percentile rank.

        Args:
            ibs_raw: Current IBS value.
            ibs_history: Array of past IBS values for percentile computation.
        """
        history = np.asarray(ibs_history, dtype=float)
        valid = history[~np.isnan(history)]
        if len(valid) == 0:
            return "neutral"
        pct = float(np.mean(valid <= ibs_raw))
        if pct < self._config.low_threshold:
            return "buy"
        if pct > self._config.high_threshold:
            return "sell"
        return "neutral"

    def backtest_ibs(self, ohlc_df: pd.DataFrame) -> dict[str, float]:
        """Simple backtest: buy at open after low IBS day, sell at close.

        Requires columns: open, high, low, close.
        Returns dict with keys: hit_rate, mean_return, n_trades, sharpe.
        """
        df = self.compute_batch(ohlc_df)
        # Next-day open and close for return calculation
        df["next_open"] = df["open"].shift(-1)
        df["next_close"] = df["close"].shift(-1)
        df["next_return"] = (df["next_close"] - df["next_open"]) / df["next_open"]

        # Buy signal: IBS percentile below low_threshold
        buy_mask = df["ibs_percentile"] < self._config.low_threshold
        trades = df.loc[buy_mask, "next_return"].dropna()

        n_trades = len(trades)
        if n_trades == 0:
            return {
                "hit_rate": 0.0,
                "mean_return": 0.0,
                "n_trades": 0,
                "sharpe": 0.0,
            }

        hit_rate = float(np.mean(trades > 0))
        mean_return = float(trades.mean())
        std_return = float(trades.std())
        sharpe = (mean_return / std_return * np.sqrt(252)) if std_return > 0 else 0.0

        return {
            "hit_rate": hit_rate,
            "mean_return": mean_return,
            "n_trades": n_trades,
            "sharpe": sharpe,
        }
