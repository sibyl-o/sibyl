"""Avellaneda-Stoikov (2008) optimal market making.

Computes the optimal bid and ask quotes for a market maker who manages
inventory risk over a finite time horizon.  Two key formulas:

1. **Reservation price** — the market maker's private valuation,
   adjusted for inventory risk:

       r(s, q, t) = s - q * gamma * sigma^2 * (T - t)

   where *s* is the mid-price, *q* is inventory, *gamma* is risk aversion,
   *sigma* is volatility, and *(T - t)* is time remaining.

2. **Optimal spread** — the total bid-ask spread around the reservation
   price:

       delta = gamma * sigma^2 * (T - t) + (2 / gamma) * ln(1 + gamma / k)

   where *k* is the order arrival intensity (higher = tighter spreads).

The reservation price shifts quotes toward inventory reduction (same
effect as linear skew, but derived from optimal control theory).  The
spread widens with volatility and inventory risk, and tightens when
order flow is strong (high *k*).

This module provides the pure math; it does NOT subclass MarketMaker.
Instead, it can be composed into MarketMaker via a config flag or used
as a standalone quoting engine.

Usage::

    as_model = AvellanedaStoikov(AvellanedaStoikovConfig(
        gamma=0.1, sigma=2.0, k=0.5, horizon_seconds=3600,
    ))
    quotes = as_model.compute_quotes(
        mid_cents=50, inventory=5, elapsed_seconds=1800,
    )
    print(f"Bid: {quotes.bid_cents}, Ask: {quotes.ask_cents}")

References:
    Avellaneda, M. & Stoikov, S. (2008). "High-frequency trading in a
    limit order book." Quantitative Finance, 8(3), 217-224.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class AvellanedaStoikovConfig:
    """Parameters for the Avellaneda-Stoikov market making model.

    Attributes:
        gamma: Inventory risk aversion. Higher = more aggressive
            inventory reduction. Units: 1/cents.
        sigma: Asset volatility in cents per unit time. For prediction
            markets, this is the standard deviation of mid-price changes.
        k: Order arrival intensity (Poisson rate). Higher = tighter
            spread (more competition). Units: orders/second.
        horizon_seconds: Total time horizon for inventory management.
            At T, inventory must be flat (or we accept residual risk).
        min_spread_cents: Floor on total spread.
        max_spread_cents: Cap on total spread.
    """

    gamma: float = 0.001  # risk aversion (per-cent scale for prediction markets)
    sigma: float = 0.5  # volatility (cents per root-second, ~1-2 cent moves per minute)
    k: float = 0.1  # order arrival intensity (predictions markets are thinner)
    horizon_seconds: float = 3600.0  # 1 hour
    min_spread_cents: int = 2
    max_spread_cents: int = 20
    bar_portion_alpha: float = 0.0  # Weight for bar-portion signal (0 = disabled)

    def __post_init__(self) -> None:
        if self.gamma <= 0:
            raise ValueError(f"gamma must be > 0, got {self.gamma}")
        if self.sigma <= 0:
            raise ValueError(f"sigma must be > 0, got {self.sigma}")
        if self.k <= 0:
            raise ValueError(f"k must be > 0, got {self.k}")
        if self.horizon_seconds <= 0:
            raise ValueError(
                f"horizon_seconds must be > 0, got {self.horizon_seconds}",
            )


@dataclass(frozen=True, slots=True)
class ASQuotes:
    """Optimal bid/ask quotes from the AS model.

    Attributes:
        bid_cents: Optimal bid price (integer cents, clamped to [1, 99]).
        ask_cents: Optimal ask price (integer cents, clamped to [1, 99]).
        reservation_cents: Reservation price (may be fractional).
        optimal_spread_cents: Raw optimal spread before clamping.
        time_remaining_frac: Fraction of horizon remaining.
    """

    bid_cents: int | None
    ask_cents: int | None
    reservation_cents: float
    optimal_spread_cents: float
    time_remaining_frac: float

    @property
    def is_valid(self) -> bool:
        """Check that bid < ask and both in valid range."""
        if self.bid_cents is None or self.ask_cents is None:
            return False
        return 1 <= self.bid_cents < self.ask_cents <= 99


class AvellanedaStoikov:
    """Avellaneda-Stoikov (2008) optimal quoting model.

    Stateless: all state (mid, inventory, time) is passed in per call.
    Can be shared across contracts with different parameters by creating
    multiple instances.
    """

    def __init__(self, config: AvellanedaStoikovConfig | None = None) -> None:
        self._config = config or AvellanedaStoikovConfig()

    @property
    def config(self) -> AvellanedaStoikovConfig:
        return self._config

    @staticmethod
    def bar_portion(
        open_cents: float,
        high_cents: float,
        low_cents: float,
        close_cents: float,
    ) -> float:
        """Bar Portion signal: BP = (close - open) / (high - low).

        Stoikov (2024): directional signal in [-1, +1].
        +1 = strong bullish, -1 = strong bearish, 0 = doji.
        """
        range_ = high_cents - low_cents
        if range_ < 0.01:
            return 0.0
        return (close_cents - open_cents) / range_

    def reservation_price(
        self,
        mid_cents: float,
        inventory: float,
        elapsed_seconds: float,
        bar_portion_signal: float = 0.0,
    ) -> float:
        """Compute the reservation (indifference) price.

        r = s - q * gamma * sigma^2 * (T - t)

        Args:
            mid_cents: Current mid-price in cents.
            inventory: Net position (positive = long).
            elapsed_seconds: Time elapsed since start.
            bar_portion_signal: Bar Portion directional signal in [-1, +1].

        Returns:
            Reservation price in cents (can be fractional).
        """
        T = self._config.horizon_seconds
        t = min(elapsed_seconds, T)
        tau = T - t  # time remaining

        gamma = self._config.gamma
        sigma = self._config.sigma

        r = mid_cents - inventory * gamma * sigma * sigma * tau
        # Stoikov (2024): bar-portion directional term
        if self._config.bar_portion_alpha != 0 and bar_portion_signal != 0:
            r += self._config.bar_portion_alpha * bar_portion_signal
        return r

    def optimal_spread(self, elapsed_seconds: float) -> float:
        """Compute the optimal total spread.

        delta = gamma * sigma^2 * (T - t) + (2 / gamma) * ln(1 + gamma / k)

        Args:
            elapsed_seconds: Time elapsed since start.

        Returns:
            Optimal total spread in cents (can be fractional).
        """
        T = self._config.horizon_seconds
        t = min(elapsed_seconds, T)
        tau = T - t

        gamma = self._config.gamma
        sigma = self._config.sigma
        k = self._config.k

        time_component = gamma * sigma * sigma * tau
        intensity_component = (2.0 / gamma) * math.log(1.0 + gamma / k)

        return time_component + intensity_component

    def compute_quotes(
        self,
        mid_cents: float,
        inventory: float,
        elapsed_seconds: float,
        bar_portion_signal: float = 0.0,
    ) -> ASQuotes:
        """Compute optimal bid and ask quotes.

        Args:
            mid_cents: Current mid-price (cents).
            inventory: Net position (positive = long).
            elapsed_seconds: Time elapsed since start.
            bar_portion_signal: Bar Portion directional signal in [-1, +1].

        Returns:
            ASQuotes with optimal bid/ask and diagnostics.
        """
        T = self._config.horizon_seconds
        t = min(elapsed_seconds, T)
        tau_frac = (T - t) / T if T > 0 else 0.0

        reservation = self.reservation_price(
            mid_cents,
            inventory,
            elapsed_seconds,
            bar_portion_signal=bar_portion_signal,
        )
        spread = self.optimal_spread(elapsed_seconds)

        # Clamp spread
        spread = max(self._config.min_spread_cents, min(self._config.max_spread_cents, spread))
        half_spread = spread / 2.0

        bid_raw = reservation - half_spread
        ask_raw = reservation + half_spread

        bid = _clamp_price(bid_raw)
        ask = _clamp_price(ask_raw)

        # Ensure no crossed quotes
        if bid is not None and ask is not None and bid >= ask:
            mid_int = round(reservation)
            bid = _clamp_price(mid_int - 1)
            ask = _clamp_price(mid_int + 1)

        return ASQuotes(
            bid_cents=bid,
            ask_cents=ask,
            reservation_cents=reservation,
            optimal_spread_cents=spread,
            time_remaining_frac=tau_frac,
        )


def _clamp_price(price: float) -> int | None:
    """Clamp to valid prediction market range [1, 99]."""
    rounded = round(price)
    if rounded < 1 or rounded > 99:
        return None
    return rounded


@dataclass
class FillBucket:
    """Fill-rate observation at a given price distance from mid."""

    distance_cents: float
    fill_rate: float
    n_observations: int


class ASCalibrator:
    """Calibrate A-S intensity parameters from fill history.

    λ(δ) = A · exp(-k · δ)

    Fit via log-linear regression: ln(λ) = ln(A) - k·δ

    Reference: Quant SE #4 — pitfalls:
    - Record fill rates, not jump rates
    - Fill rates must decrease with δ (k > 0)
    """

    def __init__(self, n_buckets: int = 10, max_distance_cents: float = 20.0):
        self._n_buckets = n_buckets
        self._max_distance = max_distance_cents
        self._fill_history: list[tuple[float, float]] = []  # (distance, timestamp)
        self._last_calibration_n: int = 0

    def record_fill(self, distance_cents: float, timestamp: float) -> None:
        """Record a fill at given distance from mid."""
        if distance_cents < 0:
            return
        self._fill_history.append((distance_cents, timestamp))

    def calibrate(self) -> tuple[float, float] | None:
        """Fit A, k from fill history via log-linear regression.

        Returns (A, k) or None if insufficient data or invalid fit.
        """
        if len(self._fill_history) < 20:
            return None

        bucket_width = self._max_distance / self._n_buckets
        buckets: dict[int, list[float]] = {}
        for dist, ts in self._fill_history:
            b = min(int(dist / bucket_width), self._n_buckets - 1)
            buckets.setdefault(b, []).append(ts)

        points: list[tuple[float, float]] = []
        for b, timestamps in sorted(buckets.items()):
            if len(timestamps) < 2:
                continue
            ts_sorted = sorted(timestamps)
            duration_hrs = (ts_sorted[-1] - ts_sorted[0]) / 3600.0
            if duration_hrs < 0.01:
                continue
            rate = len(timestamps) / duration_hrs
            mid_distance = (b + 0.5) * bucket_width
            points.append((mid_distance, rate))

        if len(points) < 3:
            return None

        import numpy as np

        distances = np.array([p[0] for p in points])
        log_rates = np.log(np.array([p[1] for p in points]))

        len(distances)
        x_mean = float(np.mean(distances))
        y_mean = float(np.mean(log_rates))
        xy = float(np.sum((distances - x_mean) * (log_rates - y_mean)))
        xx = float(np.sum((distances - x_mean) ** 2))

        if xx < 1e-12:
            return None

        slope = xy / xx  # -k
        intercept = y_mean - slope * x_mean  # ln(A)

        k = -slope
        A = math.exp(intercept)

        if k <= 0:
            return None

        self._last_calibration_n = len(self._fill_history)
        return (A, k)

    def needs_recalibration(self, threshold: int = 50) -> bool:
        """True when enough new fills since last calibration."""
        return len(self._fill_history) - self._last_calibration_n >= threshold


class AdverseSelectionSkew:
    """Real-time fill asymmetry detector for market making.

    Tracks buy/sell fill counts over a rolling window. When one side
    fills 2x+ the other, signals informed flow -> widen spread + shift mid.

    Reference: Elite Trader #12 -- fill asymmetry detection.
    """

    def __init__(self, window: int = 50) -> None:
        from collections import deque

        self._buys: deque[float] = deque(maxlen=window)
        self._sells: deque[float] = deque(maxlen=window)

    def record_fill(self, side: str, timestamp: float) -> None:
        """Record a fill. side must be 'buy' or 'sell'."""
        if side == "buy":
            self._buys.append(timestamp)
        elif side == "sell":
            self._sells.append(timestamp)

    @property
    def asymmetry_ratio(self) -> float:
        """Ratio of dominant side to weak side. 1.0 = balanced, 2.0+ = informed."""
        b, s = len(self._buys), len(self._sells)
        if b == 0 and s == 0:
            return 1.0
        return max(b, s) / max(min(b, s), 1)

    @property
    def informed_flow_detected(self) -> bool:
        """True when fill asymmetry >= 2.0."""
        return self.asymmetry_ratio >= 2.0

    def spread_multiplier(self) -> float:
        """Spread widening factor: 1.0 normal, up to 1.5 for informed flow."""
        ratio = self.asymmetry_ratio
        if ratio < 2.0:
            return 1.0
        return min(1.5, 1.0 + (ratio - 2.0) * 0.1)

    def mid_shift_cents(self) -> float:
        """Shift mid away from dominant side. +ve = shift up (more buys)."""
        b, s = len(self._buys), len(self._sells)
        if b + s < 10:
            return 0.0
        imbalance = (b - s) / (b + s)
        return imbalance * 2.0  # Max +/-2c shift
