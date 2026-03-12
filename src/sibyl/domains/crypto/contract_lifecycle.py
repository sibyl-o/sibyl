"""Contract lifecycle model for prediction markets.

Models the characteristic phases that binary contracts traverse from
listing to settlement:

1. **Opening phase** — High uncertainty premium, wide spreads, low
   volume.  New contracts often trade above (YES bias) or below
   (NO bias) fair value due to liquidity constraints.

2. **Price discovery phase** — Information arrival narrows the
   uncertainty band.  Volume peaks as informed traders enter.
   Convergence rate is fastest during this period.

3. **Mature phase** — Price oscillates near consensus value.
   Spread tightens, volume normalizes.  Mean-reversion strategies
   perform best here.

4. **Terminal phase** — Near settlement, price pins toward 0 or 100
   as uncertainty resolves.  Gamma risk is highest; ExpiryGammaScaler
   handles position reduction.

Each phase has different alpha characteristics:
- Opening → trend-following (momentum from early price discovery)
- Discovery → directional (informed flow, model edge > spread)
- Mature → mean-reversion (overreaction fading)
- Terminal → settlement boost (high-confidence convergence)

Usage::

    model = ContractLifecycleModel(ContractLifecycleConfig(
        opening_hours=24, terminal_hours=4,
    ))
    stage = model.classify(hours_listed=12, hours_to_settlement=36)
    features = model.extract_features(
        hours_listed=12, hours_to_settlement=36,
        current_price=65, volume_history=[100, 200, 500, 300],
    )

References:
    Wolfers, J. & Zitzewitz, E. (2004). "Prediction Markets."
    Journal of Economic Perspectives, 18(2), 107-126.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import IntEnum

import numpy as np

logger = logging.getLogger(__name__)


class LifecycleStage(IntEnum):
    """Contract lifecycle phase (ordinal encoding for ML features)."""

    OPENING = 0
    DISCOVERY = 1
    MATURE = 2
    TERMINAL = 3


@dataclass
class ContractLifecycleConfig:
    """Configuration for contract lifecycle model.

    Attributes:
        opening_hours: Hours after listing considered "opening" phase.
        terminal_hours: Hours before settlement considered "terminal" phase.
        discovery_fraction: Fraction of remaining lifetime (after opening,
            before terminal) classified as "discovery" vs "mature".
            E.g., 0.4 means first 40% of mid-life is discovery.
        terminal_pin_threshold: Price distance from 0 or 100 (cents)
            below which we consider the contract "pinned".
    """

    opening_hours: float = 24.0
    terminal_hours: float = 4.0
    discovery_fraction: float = 0.4
    terminal_pin_threshold: int = 10  # within 10 cents of 0 or 100

    def __post_init__(self) -> None:
        if self.opening_hours < 0:
            raise ValueError(
                f"opening_hours must be >= 0, got {self.opening_hours}",
            )
        if self.terminal_hours < 0:
            raise ValueError(
                f"terminal_hours must be >= 0, got {self.terminal_hours}",
            )
        if not 0.0 < self.discovery_fraction < 1.0:
            raise ValueError(
                f"discovery_fraction must be in (0, 1), got {self.discovery_fraction}",
            )


@dataclass(frozen=True, slots=True)
class LifecycleFeatures:
    """Features extracted from contract lifecycle analysis.

    Attributes:
        stage: Current lifecycle stage (0-3, ordinal).
        time_fraction_elapsed: Fraction of total lifetime elapsed [0, 1].
        convergence_rate: Estimated rate of price convergence (higher =
            faster convergence toward terminal value). NaN if insufficient data.
        terminal_proximity: How close the price is to 0 or 100 in cents.
            Lower = more terminal-like behavior.
        volume_lifecycle_ratio: Current volume relative to lifetime
            average. > 1 means above-average activity.
        opening_premium: Estimated uncertainty premium (distance from
            50 cents, normalized).  Higher in opening phase.
    """

    stage: int
    time_fraction_elapsed: float
    convergence_rate: float
    terminal_proximity: float
    volume_lifecycle_ratio: float
    opening_premium: float


class ContractLifecycleModel:
    """Classify contract lifecycle stage and extract lifecycle features.

    Stateless: all state is passed in per call.  Can be shared across
    multiple contracts.
    """

    def __init__(
        self,
        config: ContractLifecycleConfig | None = None,
    ) -> None:
        self._config = config or ContractLifecycleConfig()

    @property
    def config(self) -> ContractLifecycleConfig:
        return self._config

    def classify(
        self,
        hours_listed: float,
        hours_to_settlement: float,
    ) -> LifecycleStage:
        """Classify the current lifecycle stage.

        Args:
            hours_listed: Hours since contract was first listed.
            hours_to_settlement: Hours remaining until settlement.

        Returns:
            LifecycleStage enum value.
        """
        # Terminal takes priority (always reduce risk near settlement)
        if hours_to_settlement <= self._config.terminal_hours:
            return LifecycleStage.TERMINAL

        # Opening phase
        if hours_listed <= self._config.opening_hours:
            return LifecycleStage.OPENING

        # Remaining time between opening and terminal
        total_lifetime = hours_listed + hours_to_settlement
        opening_end = self._config.opening_hours
        terminal_start = total_lifetime - self._config.terminal_hours
        mid_life = terminal_start - opening_end

        if mid_life <= 0:
            # Lifecycle too short for discovery/mature distinction
            return LifecycleStage.DISCOVERY

        # Time into mid-life
        time_into_midlife = hours_listed - opening_end
        discovery_boundary = mid_life * self._config.discovery_fraction

        if time_into_midlife <= discovery_boundary:
            return LifecycleStage.DISCOVERY

        return LifecycleStage.MATURE

    def extract_features(
        self,
        hours_listed: float,
        hours_to_settlement: float,
        current_price: float,
        volume_history: list[float] | None = None,
    ) -> LifecycleFeatures:
        """Extract lifecycle features for a contract.

        Args:
            hours_listed: Hours since contract listing.
            hours_to_settlement: Hours remaining until settlement.
            current_price: Current contract price in cents [1, 99].
            volume_history: Recent volume observations (most recent last).
                Used for volume lifecycle ratio.

        Returns:
            LifecycleFeatures with all computed values.
        """
        stage = self.classify(hours_listed, hours_to_settlement)
        total_lifetime = hours_listed + hours_to_settlement

        # Time fraction elapsed
        if total_lifetime > 0:
            time_frac = hours_listed / total_lifetime
        else:
            time_frac = 1.0

        # Terminal proximity: distance from nearest boundary (0 or 100)
        terminal_proximity = min(current_price, 100.0 - current_price)

        # Opening premium: how far from 50 (center of uncertainty)
        # Normalized to [0, 1]: 0 at price=50, 1 at price=0 or price=100
        opening_premium = abs(current_price - 50.0) / 50.0

        # Convergence rate: estimated from price trajectory
        convergence_rate = self._estimate_convergence_rate(
            current_price,
            time_frac,
        )

        # Volume lifecycle ratio
        volume_ratio = self._compute_volume_ratio(volume_history)

        return LifecycleFeatures(
            stage=int(stage),
            time_fraction_elapsed=time_frac,
            convergence_rate=convergence_rate,
            terminal_proximity=terminal_proximity,
            volume_lifecycle_ratio=volume_ratio,
            opening_premium=opening_premium,
        )

    def feature_names(self) -> list[str]:
        """Return ordered list of lifecycle feature names."""
        return [
            "lifecycle_stage",
            "lifecycle_time_frac",
            "lifecycle_convergence_rate",
            "lifecycle_terminal_proximity",
            "lifecycle_volume_ratio",
            "lifecycle_opening_premium",
        ]

    def features_as_dict(self, features: LifecycleFeatures) -> dict[str, float]:
        """Convert LifecycleFeatures to a flat dict for ML consumption."""
        return {
            "lifecycle_stage": float(features.stage),
            "lifecycle_time_frac": features.time_fraction_elapsed,
            "lifecycle_convergence_rate": features.convergence_rate,
            "lifecycle_terminal_proximity": features.terminal_proximity,
            "lifecycle_volume_ratio": features.volume_lifecycle_ratio,
            "lifecycle_opening_premium": features.opening_premium,
        }

    @staticmethod
    def _estimate_convergence_rate(
        current_price: float,
        time_fraction: float,
    ) -> float:
        """Estimate convergence rate from price and time position.

        In a well-functioning prediction market, prices converge to
        0 or 100 as settlement approaches.  The convergence rate
        measures how fast this is happening relative to time elapsed.

        A simple model: if the contract has been listed for fraction t
        of its lifetime and the price is at distance d from the nearest
        boundary, the expected distance under uniform convergence would
        be d_0 * (1 - t).  The convergence rate is how much faster (or
        slower) actual convergence is relative to this baseline.

        Returns NaN if time_fraction is 0 (can't measure yet).
        """
        if time_fraction <= 0.0:
            return float("nan")

        distance_from_boundary = min(current_price, 100.0 - current_price)

        # Under uniform convergence from a starting point of 50
        # (maximum uncertainty), expected distance = 50 * (1 - t)
        expected_distance = 50.0 * (1.0 - time_fraction)

        if expected_distance <= 0.0:
            # At settlement: convergence rate is infinite if price isn't pinned
            return 5.0 if distance_from_boundary > 5.0 else 0.0

        # Rate > 1 = converging faster than baseline
        # Rate < 1 = converging slower (price stuck near 50)
        rate = 1.0 - (distance_from_boundary / expected_distance)
        # Clamp to [-2, 2] to prevent extreme values
        return max(-2.0, min(2.0, rate))

    @staticmethod
    def _compute_volume_ratio(
        volume_history: list[float] | None,
    ) -> float:
        """Compute ratio of recent volume to lifetime average.

        Uses last observation vs mean of all observations.
        Returns NaN if no volume data.
        """
        if not volume_history or len(volume_history) < 2:
            return float("nan")

        arr = np.array(volume_history, dtype=np.float64)
        mean_vol = float(np.mean(arr))
        if mean_vol <= 0:
            return float("nan")

        return float(arr[-1]) / mean_vol
