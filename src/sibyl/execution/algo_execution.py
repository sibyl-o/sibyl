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
        self, total_quantity: int, n_steps: int | None = None,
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
        self, total_quantity: int, volume_profile: list[float],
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
