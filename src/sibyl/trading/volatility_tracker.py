"""EWMA realized-volatility tracker with Kelly scaling output.

Subscribes to :class:`SettlementBus` to accumulate P&L observations.
Exposes :meth:`kelly_scale` which returns a multiplicative factor in
``[min_kelly_scale, 1.0]`` — use it to reduce position sizing when
realized volatility exceeds a target threshold.

Design: When realized vol is at or below ``target_vol``, ``kelly_scale()``
returns 1.0 (no change).  When vol exceeds target, Kelly fraction is
linearly reduced, bottoming out at ``min_kelly_scale``.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


@dataclass
class VolatilityTrackerConfig:
    """Tunables for :class:`VolatilityTracker`."""

    window: int = 50
    halflife: float = 24.0
    target_vol: float = 0.10
    min_kelly_scale: float = 0.3
    enabled: bool = True


class VolatilityTracker:
    """EWMA realized volatility from settlement P&L.

    Implements the ``SettlementSubscriber`` protocol (duck-typed).

    Parameters
    ----------
    config : VolatilityTrackerConfig | None
        Tunable thresholds.  ``None`` → sensible defaults.
    """

    def __init__(self, config: VolatilityTrackerConfig | None = None) -> None:
        self._config = config or VolatilityTrackerConfig()

        # Decay factor for EWMA: alpha = 1 - exp(-ln2 / halflife)
        hl = max(self._config.halflife, 1.0)
        self._alpha: float = 1.0 - math.exp(-math.log(2.0) / hl)

        self._pnl_history: deque[float] = deque(maxlen=self._config.window)
        self._ewma_var: float = 0.0
        self._ewma_mean: float = 0.0
        self._n_updates: int = 0
        self._initialized: bool = False

    # -- SettlementSubscriber protocol ------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        """Ingest a settlement and update EWMA variance estimate."""
        if not self._config.enabled:
            return

        # Normalize PnL: cents → fraction of a $100 bankroll
        pnl_frac = event.realized_pnl_cents / 10000.0
        self._pnl_history.append(pnl_frac)
        self._n_updates += 1

        if not self._initialized:
            self._ewma_mean = pnl_frac
            self._ewma_var = 0.0
            self._initialized = True
            return

        # EWMA update (Welford-style for online variance)
        alpha = self._alpha
        delta = pnl_frac - self._ewma_mean
        self._ewma_mean = (1.0 - alpha) * self._ewma_mean + alpha * pnl_frac
        self._ewma_var = (1.0 - alpha) * (self._ewma_var + alpha * delta * delta)

    # -- Public interface -------------------------------------------------

    @property
    def realized_vol(self) -> float:
        """Current EWMA volatility estimate (std dev)."""
        if self._n_updates < 2:
            return 0.0
        return math.sqrt(max(self._ewma_var, 0.0))

    def kelly_scale(self) -> float:
        """Multiplicative Kelly adjustment in [min_kelly_scale, 1.0].

        Returns 1.0 when realized vol ≤ target_vol.
        Linearly reduces toward min_kelly_scale when vol rises above target.
        Bottoms out at min_kelly_scale when vol ≥ 2× target.
        """
        if not self._config.enabled or self._n_updates < 2:
            return 1.0

        vol = self.realized_vol
        target = self._config.target_vol

        if target <= 0.0 or vol <= target:
            return 1.0

        # Linear interpolation: target → 1.0, 2×target → min_scale
        t = min((vol - target) / target, 1.0)
        return 1.0 - t * (1.0 - self._config.min_kelly_scale)

    @property
    def n_updates(self) -> int:
        return self._n_updates

    @property
    def is_active(self) -> bool:
        """True when enough data has accumulated for meaningful estimates."""
        return self._n_updates >= 2 and self._config.enabled
