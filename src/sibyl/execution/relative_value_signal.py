"""Composite relative value signal for cross-venue routing.

Combines three microstructure signals into a single scalar in [-1, 1]
that indicates which exchange is preferred for order routing:

1. **Hasbrouck information share** — routes to the venue leading price
   discovery (from :class:`PriceDiscoveryShare`).
2. **Latency arb BPS** — routes away from the venue being adversely
   selected (from :class:`LatencyArbDetector`).
3. **Mean reversion z-score** — routes to the venue whose price is
   temporarily dislocated and likely to revert.

Positive signal → venue A preferred.  Negative → venue B.  Near-zero
→ neutral (no strong preference).

The ``signal_threshold`` gates: signals with ``|signal| < threshold``
return ``"neutral"`` to avoid churn on noise.

Usage::

    rv = RelativeValueSignal()
    sig = rv.compute(hasbrouck_is=0.7, latency_arb_bps=25.0, mean_rev_z=-1.2)
    pref = rv.get_venue_preference(sig)
    print(f"Signal: {sig:.3f}, prefer: {pref}")

References:
    Hasbrouck, J. (1995). "One Security, Many Markets."
    Foucault, T. & Menkveld, A.J. (2008). "Competition for Order Flow."
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RVSignalConfig:
    """Weights and threshold for the composite relative value signal."""

    hasbrouck_weight: float = 0.4
    latency_arb_weight: float = 0.3
    mean_rev_weight: float = 0.3
    signal_threshold: float = 0.1  # minimum |signal| to act

    def __post_init__(self) -> None:
        total = self.hasbrouck_weight + self.latency_arb_weight + self.mean_rev_weight
        if abs(total) < 1e-10:
            raise ValueError("At least one weight must be non-zero")
        if self.signal_threshold < 0:
            raise ValueError(
                f"signal_threshold must be >= 0, got {self.signal_threshold}"
            )


class RelativeValueSignal:
    """Composite relative value signal for cross-venue routing.

    Each component is normalized to roughly [-1, 1] via tanh before
    weighting.  The composite is clipped to [-1, 1].

    Components:
        hasbrouck_is: Information share of venue A (0 to 1).  Centered at
            0.5 and scaled so that IS=1 → +1, IS=0 → -1.
        latency_arb_bps: Divergence in basis points.  Positive means venue
            A is cheaper.  Passed through tanh(bps/100) for normalization.
        mean_rev_z: Z-score of price dislocation.  Positive means venue A
            is below fair value (expected to revert up → buy on A).
    """

    def __init__(self, config: RVSignalConfig | None = None) -> None:
        self._config = config or RVSignalConfig()

    def compute(
        self,
        hasbrouck_is: float = 0.5,
        latency_arb_bps: float = 0.0,
        mean_rev_z: float = 0.0,
    ) -> float:
        """Compute composite signal in [-1, 1].

        Positive = venue A preferred, negative = venue B.
        """
        # Normalize Hasbrouck IS: center at 0.5, map [0,1] → [-1,1]
        is_component = 2.0 * (hasbrouck_is - 0.5)

        # Normalize latency arb via tanh (100 bps ≈ 0.76 contribution)
        arb_component = float(np.tanh(latency_arb_bps / 100.0))

        # Normalize mean-reversion z-score via tanh
        mr_component = float(np.tanh(mean_rev_z))

        raw = (
            self._config.hasbrouck_weight * is_component
            + self._config.latency_arb_weight * arb_component
            + self._config.mean_rev_weight * mr_component
        )

        return float(np.clip(raw, -1.0, 1.0))

    def get_venue_preference(self, signal: float) -> str:
        """Map composite signal to venue preference.

        Returns ``"venue_a"``, ``"venue_b"``, or ``"neutral"``.
        """
        if abs(signal) <= self._config.signal_threshold:
            return "neutral"
        return "venue_a" if signal > 0 else "venue_b"
