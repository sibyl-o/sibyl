"""Volume and dollar bar aggregators for information-driven sampling.

Implements De Prado AFML Ch.2: bars are emitted based on cumulative
volume or dollar volume thresholds, rather than fixed time intervals.
This produces bars that sample more frequently during high-activity
periods and less during quiet periods.

Usage:
    agg = DollarBarAggregator(threshold_usd=1_000_000)
    bars = agg.process_trades(trades)
    features = compute_dollar_bar_features(bars)
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True, slots=True)
class Trade:
    """Single trade tick."""

    timestamp: float  # epoch seconds
    price: float
    amount: float  # base asset quantity
    direction: str  # "buy" or "sell"


@dataclass(frozen=True, slots=True)
class AggregatedBar:
    """OHLCV bar emitted by volume/dollar bar aggregators."""

    start_ts: float
    end_ts: float
    open: float
    high: float
    low: float
    close: float
    volume: float
    dollar_volume: float
    n_trades: int
    buy_volume_pct: float  # fraction of volume from buy-side trades


class DollarBarAggregator:
    """Emit a bar each time cumulative dollar volume >= threshold.

    Buffer carries over between ``process_trades()`` calls (streaming-friendly).
    Partial bars at end of input are NOT emitted (remain in buffer).
    """

    def __init__(self, threshold_usd: float = 1_000_000) -> None:
        if threshold_usd <= 0:
            raise ValueError("threshold_usd must be positive")
        self._threshold = threshold_usd
        self._buffer: list[Trade] = []
        self._cumulative_dollar_vol: float = 0.0

    @property
    def threshold(self) -> float:
        """Return the dollar volume threshold."""
        return self._threshold

    @property
    def buffer_size(self) -> int:
        """Return current number of buffered trades."""
        return len(self._buffer)

    def process_trades(self, trades: list[Trade]) -> list[AggregatedBar]:
        """Accumulate trades, emit a bar each time cumulative dollar volume >= threshold."""
        bars: list[AggregatedBar] = []
        for trade in trades:
            if trade.price < 0:
                raise ValueError(f"Negative price: {trade.price}")
            dollar_val = trade.price * trade.amount
            self._buffer.append(trade)
            self._cumulative_dollar_vol += dollar_val
            if self._cumulative_dollar_vol >= self._threshold:
                bars.append(self._emit_bar())
        return bars

    def _emit_bar(self) -> AggregatedBar:
        """Build OHLCV bar from buffer, reset accumulator."""
        prices = [t.price for t in self._buffer]
        total_volume = sum(t.amount for t in self._buffer)
        total_dollar_volume = sum(t.price * t.amount for t in self._buffer)
        buy_volume = sum(t.amount for t in self._buffer if t.direction == "buy")
        buy_pct = buy_volume / total_volume if total_volume > 0 else 0.0

        bar = AggregatedBar(
            start_ts=self._buffer[0].timestamp,
            end_ts=self._buffer[-1].timestamp,
            open=prices[0],
            high=max(prices),
            low=min(prices),
            close=prices[-1],
            volume=total_volume,
            dollar_volume=total_dollar_volume,
            n_trades=len(self._buffer),
            buy_volume_pct=buy_pct,
        )

        self._buffer = []
        self._cumulative_dollar_vol = 0.0
        return bar


class VolumeBarAggregator:
    """Emit a bar each time cumulative volume (base asset quantity) >= threshold.

    Same streaming semantics as DollarBarAggregator.
    """

    def __init__(self, threshold_contracts: float = 100.0) -> None:
        if threshold_contracts <= 0:
            raise ValueError("threshold_contracts must be positive")
        self._threshold = threshold_contracts
        self._buffer: list[Trade] = []
        self._cumulative_volume: float = 0.0

    @property
    def threshold(self) -> float:
        """Return the volume threshold."""
        return self._threshold

    @property
    def buffer_size(self) -> int:
        """Return current number of buffered trades."""
        return len(self._buffer)

    def process_trades(self, trades: list[Trade]) -> list[AggregatedBar]:
        """Accumulate trades, emit a bar each time cumulative volume >= threshold."""
        bars: list[AggregatedBar] = []
        for trade in trades:
            if trade.price < 0:
                raise ValueError(f"Negative price: {trade.price}")
            self._buffer.append(trade)
            self._cumulative_volume += trade.amount
            if self._cumulative_volume >= self._threshold:
                bars.append(self._emit_bar())
        return bars

    def _emit_bar(self) -> AggregatedBar:
        """Build OHLCV bar from buffer, reset accumulator."""
        prices = [t.price for t in self._buffer]
        total_volume = sum(t.amount for t in self._buffer)
        total_dollar_volume = sum(t.price * t.amount for t in self._buffer)
        buy_volume = sum(t.amount for t in self._buffer if t.direction == "buy")
        buy_pct = buy_volume / total_volume if total_volume > 0 else 0.0

        bar = AggregatedBar(
            start_ts=self._buffer[0].timestamp,
            end_ts=self._buffer[-1].timestamp,
            open=prices[0],
            high=max(prices),
            low=min(prices),
            close=prices[-1],
            volume=total_volume,
            dollar_volume=total_dollar_volume,
            n_trades=len(self._buffer),
            buy_volume_pct=buy_pct,
        )

        self._buffer = []
        self._cumulative_volume = 0.0
        return bar


class TickImbalanceBarAggregator:
    """Emit a bar when cumulative signed tick imbalance exceeds a threshold.

    De Prado AFML Ch.2: Tick imbalance bars (TIBs) sample the market when
    order flow becomes sufficiently asymmetric.  Each trade is assigned a
    sign (+1 for uptick, -1 for downtick, carry-forward for zero-tick),
    and the cumulative signed imbalance is tracked.  A bar is emitted when
    |cumulative_imbalance| >= threshold.

    This captures information *events* — periods where one side of the
    market dominates — rather than fixed time or volume windows.

    Streaming-friendly: buffer carries over between ``process_trades()``
    calls.  Partial bars at end of input are NOT emitted.
    """

    def __init__(self, threshold: float = 50.0) -> None:
        if threshold <= 0:
            raise ValueError("threshold must be positive")
        self._threshold = threshold
        self._buffer: list[Trade] = []
        self._cumulative_imbalance: float = 0.0
        self._prev_price: float | None = None
        self._last_tick: int = 0  # last non-zero tick direction

    @property
    def threshold(self) -> float:
        """Return the imbalance threshold."""
        return self._threshold

    @property
    def buffer_size(self) -> int:
        """Return current number of buffered trades."""
        return len(self._buffer)

    @property
    def cumulative_imbalance(self) -> float:
        """Return current cumulative signed tick imbalance."""
        return self._cumulative_imbalance

    def process_trades(self, trades: list[Trade]) -> list[AggregatedBar]:
        """Accumulate trades, emit a bar when |imbalance| >= threshold."""
        bars: list[AggregatedBar] = []
        for trade in trades:
            if trade.price < 0:
                raise ValueError(f"Negative price: {trade.price}")

            # Classify tick direction
            tick = self._classify_tick(trade.price)
            self._buffer.append(trade)
            self._cumulative_imbalance += tick

            if abs(self._cumulative_imbalance) >= self._threshold:
                bars.append(self._emit_bar())
        return bars

    def _classify_tick(self, price: float) -> int:
        """Classify a trade as +1 (uptick) or -1 (downtick)."""
        if self._prev_price is None:
            self._prev_price = price
            return 0

        if price > self._prev_price:
            tick = 1
        elif price < self._prev_price:
            tick = -1
        else:
            # Zero-tick: carry forward last non-zero direction
            tick = self._last_tick

        if tick != 0:
            self._last_tick = tick
        self._prev_price = price
        return tick

    def _emit_bar(self) -> AggregatedBar:
        """Build OHLCV bar from buffer, reset accumulator."""
        prices = [t.price for t in self._buffer]
        total_volume = sum(t.amount for t in self._buffer)
        total_dollar_volume = sum(t.price * t.amount for t in self._buffer)
        buy_volume = sum(t.amount for t in self._buffer if t.direction == "buy")
        buy_pct = buy_volume / total_volume if total_volume > 0 else 0.0

        bar = AggregatedBar(
            start_ts=self._buffer[0].timestamp,
            end_ts=self._buffer[-1].timestamp,
            open=prices[0],
            high=max(prices),
            low=min(prices),
            close=prices[-1],
            volume=total_volume,
            dollar_volume=total_dollar_volume,
            n_trades=len(self._buffer),
            buy_volume_pct=buy_pct,
        )

        self._buffer = []
        self._cumulative_imbalance = 0.0
        return bar


def compute_scof_features(bars: list[AggregatedBar]) -> dict[str, float]:
    """Derive SCOF and dollar speed features from aggregated bars.

    Features:
        scof_autocorr: Lag-1 autocorrelation of buy_volume_pct across bars.
            High positive values indicate persistent order flow direction.
        dollar_speed: Average dollar_volume / bar duration (USD/sec).
            Measures information processing rate in dollar time.
        scof_regime: Categorical 0=low (|scof|<0.2), 1=normal, 2=high (|scof|>0.5).

    Args:
        bars: List of AggregatedBar from any bar aggregator.

    Returns:
        Dict of 3 feature names to float values. NaN when insufficient data.
    """
    nan = float("nan")
    result: dict[str, float] = {
        "scof_autocorr": nan,
        "dollar_speed": nan,
        "scof_regime": nan,
    }

    if len(bars) < 3:
        return result

    # SCOF autocorrelation: lag-1 on buy_volume_pct
    bvp = np.array([b.buy_volume_pct for b in bars])
    if len(bvp) > 2 and np.std(bvp[:-1]) > 0 and np.std(bvp[1:]) > 0:
        scof = float(np.corrcoef(bvp[:-1], bvp[1:])[0, 1])
        result["scof_autocorr"] = scof

        # Regime classification
        abs_scof = abs(scof)
        if abs_scof < 0.2:
            result["scof_regime"] = 0.0
        elif abs_scof > 0.5:
            result["scof_regime"] = 2.0
        else:
            result["scof_regime"] = 1.0

    # Dollar speed: avg dollar_volume / duration
    durations = [b.end_ts - b.start_ts for b in bars]
    dollar_vols = [b.dollar_volume for b in bars]
    total_duration = sum(d for d in durations if d > 0)
    if total_duration > 0:
        result["dollar_speed"] = sum(dollar_vols) / total_duration

    return result


def compute_dollar_bar_features(bars: list[AggregatedBar]) -> dict[str, float]:
    """Derive 4 features from aggregated dollar bars.

    Features:
        dollar_bar_duration_var: Variance of bar durations -- higher means
            more irregular information arrival.
        dollar_bar_volume_clock: Trades per second in volume time --
            information processing speed.
        dollar_bar_return_autocorr: Lag-1 return autocorrelation in volume
            time -- captures mean reversion/momentum.
        dollar_bar_buy_imbalance: Mean buy fraction -- sustained directional
            order flow.

    Args:
        bars: List of AggregatedBar from DollarBarAggregator or VolumeBarAggregator.

    Returns:
        Dict of 4 feature names to float values. NaN when insufficient data.
    """
    nan = float("nan")
    result: dict[str, float] = {
        "dollar_bar_duration_var": nan,
        "dollar_bar_volume_clock": nan,
        "dollar_bar_return_autocorr": nan,
        "dollar_bar_buy_imbalance": nan,
    }

    if not bars:
        return result

    # Duration variance
    durations = [b.end_ts - b.start_ts for b in bars]
    if len(durations) > 1:
        result["dollar_bar_duration_var"] = float(np.var(durations))

    # Volume clock: average trades per second in volume time
    mean_duration = float(np.mean(durations))
    mean_n_trades = float(np.mean([b.n_trades for b in bars]))
    if mean_duration > 0:
        result["dollar_bar_volume_clock"] = mean_n_trades / mean_duration

    # Return autocorrelation (lag-1)
    if len(bars) > 2:
        returns = []
        for i in range(1, len(bars)):
            if bars[i - 1].close > 0:
                returns.append(math.log(bars[i].close / bars[i - 1].close))
        if len(returns) > 2:
            r0 = np.array(returns[:-1])
            r1 = np.array(returns[1:])
            # Guard against constant arrays
            if np.std(r0) > 0 and np.std(r1) > 0:
                result["dollar_bar_return_autocorr"] = float(
                    np.corrcoef(r0, r1)[0, 1],
                )

    # Buy imbalance
    result["dollar_bar_buy_imbalance"] = float(
        np.mean([b.buy_volume_pct for b in bars]),
    )

    return result
