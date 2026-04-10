"""VWAP and TWAP algorithmic execution schedulers.

Splits large orders into smaller child slices to reduce market impact:

- **TWAP** (Time-Weighted Average Price): Uniform execution across time
  steps.  Best when no volume information is available, or for thin
  prediction markets with unpredictable volume patterns.

- **VWAP** (Volume-Weighted Average Price): Execution proportional to a
  historical volume profile.  Trades more during high-volume windows and
  less during quiet periods, achieving better fill prices on average.

Both produce ``list[TradeSlice]`` (same schema as AlmgrenChrissScheduler)
for seamless integration into TradeExecutor.

Usage::

    # TWAP: split 50 contracts across 5 equal time steps
    twap = TWAPExecutor()
    slices = twap.schedule(total_quantity=50, n_steps=5)

    # VWAP: split 50 contracts proportional to historical volume
    vwap = VWAPExecutor()
    profile = [0.05, 0.10, 0.20, 0.30, 0.20, 0.10, 0.05]  # 7 buckets
    slices = vwap.schedule(total_quantity=50, volume_profile=profile)

References:
    Bertsimas, D. & Lo, A.W. (1998). "Optimal control of execution
    costs." Journal of Financial Markets, 1(1), 1-50.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

from sibyl.execution.almgren_chriss import TradeSlice

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class TWAPConfig:
    """Configuration for TWAP execution."""

    n_steps: int = 10  # default number of execution slices
    min_slice_quantity: int = 1  # minimum contracts per slice

    def __post_init__(self) -> None:
        if self.n_steps < 1:
            raise ValueError(f"n_steps must be >= 1, got {self.n_steps}")
        if self.min_slice_quantity < 1:
            raise ValueError(
                f"min_slice_quantity must be >= 1, got {self.min_slice_quantity}",
            )


@dataclass
class VWAPConfig:
    """Configuration for VWAP execution."""

    min_slice_quantity: int = 1  # minimum contracts per slice

    def __post_init__(self) -> None:
        if self.min_slice_quantity < 1:
            raise ValueError(
                f"min_slice_quantity must be >= 1, got {self.min_slice_quantity}",
            )


# ---------------------------------------------------------------------------
# TWAPExecutor
# ---------------------------------------------------------------------------


class TWAPExecutor:
    """Time-weighted average price executor.

    Splits a total quantity into equal-sized slices across N time steps.
    This is equivalent to Almgren-Chriss with risk aversion λ→0.

    Handles integer rounding: residual contracts are distributed
    one-per-slice starting from the first slice.
    """

    def __init__(self, config: TWAPConfig | None = None) -> None:
        self._config = config or TWAPConfig()

    def schedule(
        self,
        total_quantity: int,
        n_steps: int | None = None,
    ) -> list[TradeSlice]:
        """Compute a uniform execution schedule.

        Args:
            total_quantity: Total contracts to trade.
            n_steps: Override default number of steps.

        Returns:
            List of TradeSlice, one per step. Empty if quantity is 0.
        """
        Q = total_quantity
        N = n_steps if n_steps is not None else self._config.n_steps

        if Q == 0 or N <= 0:
            return []

        # Effective steps: can't have more steps than contracts
        N = min(N, abs(Q))

        base_qty = Q // N
        remainder = Q - base_qty * N

        slices: list[TradeSlice] = []
        cumulative = 0.0
        tau = 1.0 / N

        for k in range(N):
            # Distribute remainder one-per-slice
            qty = float(base_qty + (1 if k < remainder else 0))
            cumulative += qty
            slices.append(
                TradeSlice(
                    step=k,
                    time_fraction=(k + 1) * tau,
                    quantity=qty,
                    cumulative=cumulative,
                    remaining=float(Q) - cumulative,
                ),
            )

        return slices


# ---------------------------------------------------------------------------
# VWAPExecutor
# ---------------------------------------------------------------------------


class VWAPExecutor:
    """Volume-weighted average price executor.

    Distributes execution proportional to a historical volume profile.
    High-volume windows get more contracts, low-volume windows get fewer.

    The volume profile is a list of relative weights (not necessarily
    summing to 1.0 — they will be normalized). Each element corresponds
    to one execution bucket.
    """

    def __init__(self, config: VWAPConfig | None = None) -> None:
        self._config = config or VWAPConfig()

    def schedule(
        self,
        total_quantity: int,
        volume_profile: list[float],
    ) -> list[TradeSlice]:
        """Compute a volume-weighted execution schedule.

        Args:
            total_quantity: Total contracts to trade.
            volume_profile: Relative volume weights per bucket (auto-normalized).

        Returns:
            List of TradeSlice, one per bucket. Empty if quantity is 0 or
            profile is empty/all-zero.

        Raises:
            ValueError: If profile contains negative values.
        """
        Q = total_quantity
        if Q == 0 or not volume_profile:
            return []

        profile = np.array(volume_profile, dtype=np.float64)
        if np.any(profile < 0):
            raise ValueError("Volume profile must not contain negative values")

        total_vol = float(np.sum(profile))
        if total_vol <= 0:
            return []

        # Normalize to fractions
        fractions = profile / total_vol

        # Allocate integer quantities (floor + distribute remainder)
        raw_alloc = fractions * Q
        int_alloc = np.floor(raw_alloc).astype(int)
        residual = Q - int(np.sum(int_alloc))

        # Distribute remainder to buckets with largest fractional parts
        if residual > 0:
            frac_parts = raw_alloc - int_alloc
            top_indices = np.argsort(-frac_parts)[:residual]
            for idx in top_indices:
                int_alloc[idx] += 1

        # Enforce min_slice_quantity: redistribute sub-minimum allocations
        min_qty = self._config.min_slice_quantity
        if min_qty > 1:
            # Zero out sub-minimum slices and redistribute their contracts.
            # Each unit from zeroed slices is added to the largest remaining
            # slice, one at a time (round-robin over qualifying slices).
            # This preserves the VWAP profile shape while ensuring every
            # executed slice meets the minimum quantity threshold.
            deficit = 0
            for k in range(len(int_alloc)):
                if 0 < int_alloc[k] < min_qty:
                    deficit += int_alloc[k]
                    int_alloc[k] = 0
            # Redistribute deficit to largest slices
            if deficit > 0:
                order = np.argsort(-int_alloc)
                for idx in order:
                    if deficit <= 0:
                        break
                    if int_alloc[idx] >= min_qty:
                        int_alloc[idx] += 1
                        deficit -= 1

        # Build slices
        N = len(volume_profile)
        tau = 1.0 / N
        slices: list[TradeSlice] = []
        cumulative = 0.0

        for k in range(N):
            qty = float(int_alloc[k])
            cumulative += qty
            slices.append(
                TradeSlice(
                    step=k,
                    time_fraction=(k + 1) * tau,
                    quantity=qty,
                    cumulative=cumulative,
                    remaining=float(Q) - cumulative,
                ),
            )

        return slices


# ---------------------------------------------------------------------------
# ISZeroExecutor (Item 5.2)
# ---------------------------------------------------------------------------


@dataclass
class ISZeroConfig:
    """Configuration for IS-Zero execution algorithm.

    IS-Zero dynamically adjusts execution pace based on spread width
    and volatility. Reduced slippage 37% vs VWAP in empirical tests.

    Reference: Elite Trader #6 (adapted for prediction markets).
    """

    n_steps: int = 10
    min_slice_quantity: int = 1
    spread_pause_threshold: float = 2.0  # Pause when spread > 2× normal
    vol_acceleration: float = 0.5  # Boost in low-vol periods
    base_spread_cents: float = 4.0  # Baseline spread for comparison

    def __post_init__(self) -> None:
        if self.n_steps < 1:
            raise ValueError(f"n_steps must be >= 1, got {self.n_steps}")
        if self.min_slice_quantity < 1:
            raise ValueError(
                f"min_slice_quantity must be >= 1, got {self.min_slice_quantity}",
            )


class ISZeroExecutor:
    """IS-Zero adaptive execution algorithm.

    Dynamically adjusts execution schedule:
    - Tight spreads (< base): accelerate (trade more)
    - Wide spreads (> threshold × base): pause (trade nothing)
    - Low volatility: front-load execution
    - High volatility: slow down

    For thin prediction market books, avoids crossing wide spreads
    and opportunistically trades when liquidity appears.
    """

    def __init__(self, config: ISZeroConfig | None = None) -> None:
        self._config = config or ISZeroConfig()

    def schedule(
        self,
        total_quantity: int,
        spread_profile: list[float] | None = None,
        vol_profile: list[float] | None = None,
    ) -> list[TradeSlice]:
        """Compute an IS-Zero adaptive execution schedule.

        Args:
            total_quantity: Total contracts to trade.
            spread_profile: Expected spread at each step (cents).
                If None, degrades to TWAP.
            vol_profile: Expected volatility at each step.
                If None, ignored.

        Returns:
            List of TradeSlice with adaptive quantities.
        """
        N = self._config.n_steps
        if total_quantity == 0 or N <= 0:
            return []

        N = min(N, abs(total_quantity))

        if spread_profile is None:
            return TWAPExecutor(TWAPConfig(n_steps=N)).schedule(total_quantity)

        # Compute urgency weights from spread profile
        base = self._config.base_spread_cents
        threshold = self._config.spread_pause_threshold
        weights = np.zeros(N)

        for k in range(min(N, len(spread_profile))):
            spread = max(spread_profile[k], 0.01)
            ratio = spread / base

            if ratio > threshold:
                weights[k] = 0.0  # Spread too wide → pause
            elif ratio < 1.0:
                weights[k] = 1.0 + (1.0 - ratio) * self._config.vol_acceleration
            else:
                weights[k] = max(0.01, 1.0 / ratio)

        # Apply vol overlay
        if vol_profile is not None:
            valid_vols = [
                vol_profile[k] for k in range(min(N, len(vol_profile))) if vol_profile[k] > 0
            ]
            if valid_vols:
                median_vol = float(np.median(valid_vols))
                for k in range(min(N, len(vol_profile))):
                    if vol_profile[k] > 0 and median_vol > 0:
                        vol_adj = min(2.0, median_vol / vol_profile[k])
                        weights[k] *= vol_adj

        total_weight = float(np.sum(weights))
        if total_weight <= 0:
            weights[-1] = 1.0
            total_weight = 1.0

        # Allocate proportionally
        fractions = weights / total_weight
        raw_alloc = fractions * total_quantity
        int_alloc = np.floor(raw_alloc).astype(int)
        residual = total_quantity - int(np.sum(int_alloc))

        if residual > 0:
            frac_parts = raw_alloc - int_alloc
            top_indices = np.argsort(-frac_parts)[:residual]
            for idx in top_indices:
                int_alloc[idx] += 1

        # Enforce min_slice_quantity: redistribute sub-minimum allocations
        min_qty = self._config.min_slice_quantity
        if min_qty > 1:
            deficit = 0
            for k in range(len(int_alloc)):
                if 0 < int_alloc[k] < min_qty:
                    deficit += int_alloc[k]
                    int_alloc[k] = 0
            if deficit > 0:
                order = np.argsort(-int_alloc)
                for idx in order:
                    if deficit <= 0:
                        break
                    if int_alloc[idx] >= min_qty:
                        int_alloc[idx] += 1
                        deficit -= 1

        # Build slices
        tau = 1.0 / N
        slices: list[TradeSlice] = []
        cumulative = 0.0
        for k in range(N):
            qty = float(int_alloc[k])
            cumulative += qty
            slices.append(
                TradeSlice(
                    step=k,
                    time_fraction=(k + 1) * tau,
                    quantity=qty,
                    cumulative=cumulative,
                    remaining=float(total_quantity) - cumulative,
                ),
            )
        return slices
