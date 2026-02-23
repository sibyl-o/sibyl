"""Expiry gamma position scaler.

Binary contracts have extreme gamma near expiry -- small price moves cause
large P&L swings.  This scaler reduces position sizes as time-to-expiry
approaches zero, and hard-blocks below a minimum TTE.

Usage::

    scaler = ExpiryGammaScaler(config)
    scale = scaler.scale(tte_hours=2.5)  # 0.0-1.0
    quantity = scaler.scale_quantity(base_qty, tte_hours=2.5)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class ExpiryScalerConfig:
    """Configuration for expiry gamma scaling."""

    min_tte_hours: float = 1.0      # Below: hard block (scale=0)
    ramp_start_hours: float = 24.0  # Above: no scaling (scale=1)
    min_scale: float = 0.25         # Floor scale factor at min_tte boundary

    def __post_init__(self) -> None:
        if self.min_tte_hours < 0:
            raise ValueError(
                f"min_tte_hours must be >= 0, got {self.min_tte_hours}"
            )
        if self.ramp_start_hours <= self.min_tte_hours:
            raise ValueError(
                f"ramp_start_hours ({self.ramp_start_hours}) must be > "
                f"min_tte_hours ({self.min_tte_hours})"
            )
        if not (0 < self.min_scale <= 1):
            raise ValueError(
                f"min_scale must be in (0, 1], got {self.min_scale}"
            )


class ExpiryGammaScaler:
    """Scale position sizes based on time-to-expiry.

    Linear ramp from 1.0 at ramp_start_hours down to min_scale at
    min_tte_hours.  Returns 0.0 below min_tte_hours (hard block).
    """

    def __init__(self, config: ExpiryScalerConfig | None = None) -> None:
        self._config = config or ExpiryScalerConfig()

    def scale(self, tte_hours: float | None) -> float:
        """Compute scale factor for the given time-to-expiry.

        Args:
            tte_hours: Hours until contract expiry.  None = unknown (returns 1.0).

        Returns:
            Scale factor in [0.0, 1.0].  0.0 means hard block.
        """
        if tte_hours is None:
            return 1.0

        cfg = self._config

        if tte_hours <= cfg.min_tte_hours:
            return 0.0
        if tte_hours >= cfg.ramp_start_hours:
            return 1.0

        # Linear interpolation
        t = (tte_hours - cfg.min_tte_hours) / (cfg.ramp_start_hours - cfg.min_tte_hours)
        return cfg.min_scale + t * (1.0 - cfg.min_scale)

    def scale_quantity(self, quantity: int, tte_hours: float | None) -> int:
        """Apply gamma scaling to a position quantity.

        Returns 0 for hard block, otherwise max(1, scaled_qty).
        """
        s = self.scale(tte_hours)
        if s <= 0.0:
            return 0
        return max(1, round(quantity * s))
