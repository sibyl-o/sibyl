"""Hawkes process-driven market maker.

Combines the self-exciting Hawkes intensity model with Avellaneda-Stoikov
inventory management.  During high-intensity periods (clustered order flow),
spreads widen to compensate for adverse selection risk.

    spread = base_spread * (1 + intensity_scale * lambda(t) / lambda_steady)
    reservation = mid - gamma * inventory * vol^2

The Hawkes intensity ratio captures the *endogenous* component of order flow:
when trades cluster (ratio >> 1), the market maker faces higher adverse
selection and should quote wider.  In quiet periods (ratio ~ 1), spreads
tighten to capture more flow.

Inventory skew follows the Avellaneda-Stoikov reservation price adjustment:
a positive inventory pushes the midpoint *down* (eager to sell), while a
negative inventory pushes it *up* (eager to buy).

Reference:
    Cartea, Jaimungal & Penalva (2015). "Algorithmic and High-Frequency
    Trading."  Cambridge University Press, Ch. 10.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass

import numpy as np

from sibyl.execution.hawkes_process import HawkesEstimator, HawkesParams

logger = logging.getLogger(__name__)

# Maximum intensity ratio before capping (prevents runaway spread)
_MAX_INTENSITY_RATIO = 5.0


@dataclass
class HawkesMMConfig:
    """Configuration for the Hawkes-driven market maker.

    Attributes:
        base_spread_bps: Base half-spread in basis points of the mid price.
        intensity_scale: Multiplier governing how much Hawkes intensity
            widens the spread.  0 = ignore intensity entirely.
        gamma: Inventory risk aversion coefficient.  Higher values penalise
            inventory more aggressively.
        max_position: Hard cap on absolute inventory.  Quotes on the
            aggravating side are suppressed beyond this.
        min_spread_bps: Floor on total spread (prevents crossing).
        max_spread_bps: Ceiling on total spread.
        vol_window: Number of price observations used for the trailing
            realised-volatility estimate.
    """

    base_spread_bps: float = 50.0
    intensity_scale: float = 0.5
    gamma: float = 0.1
    max_position: int = 10
    min_spread_bps: float = 10.0
    max_spread_bps: float = 200.0
    vol_window: int = 20


@dataclass(frozen=True)
class HawkesQuote:
    """A two-sided quote produced by the Hawkes market maker."""

    bid: float
    ask: float
    spread_bps: float
    hawkes_intensity: float
    inventory_skew: float
    timestamp: float


class HawkesMarketMaker:
    """Market maker that widens spreads during self-exciting order bursts.

    Usage::

        mm = HawkesMarketMaker()
        mm.on_trade(price=50.0, ts=1.0)
        mm.on_trade(price=50.1, ts=1.01)
        quote = mm.quote(mid_price=50.05, inventory=2, ts=1.02)
    """

    def __init__(self, config: HawkesMMConfig | None = None) -> None:
        self._config = config or HawkesMMConfig()
        self._estimator = HawkesEstimator(HawkesParams())
        self._prices: deque[float] = deque(maxlen=self._config.vol_window)

    # ------------------------------------------------------------------
    # Event ingestion
    # ------------------------------------------------------------------

    def on_trade(self, price: float, ts: float) -> None:
        """Record a trade event.

        Updates both the Hawkes intensity tracker and the price history
        used for realised-volatility estimation.
        """
        self._estimator.update(t=ts)
        self._prices.append(price)

    # ------------------------------------------------------------------
    # Quoting
    # ------------------------------------------------------------------

    def quote(
        self,
        mid_price: float,
        inventory: int,
        ts: float,
    ) -> HawkesQuote:
        """Compute a two-sided quote around *mid_price*.

        Steps:
        1. Read current Hawkes intensity and compute the ratio to the
           steady-state baseline.
        2. Scale the base spread by the intensity ratio.
        3. Clamp the spread to ``[min_spread_bps, max_spread_bps]``.
        4. Estimate realised volatility from the trailing price window.
        5. Compute the Avellaneda-Stoikov reservation-price adjustment.
        6. Return bid and ask around the adjusted mid.
        """
        cfg = self._config

        # 1. Hawkes intensity ratio
        intensity = self._estimator.current_intensity(t=ts)
        steady = self._estimator.params.steady_state_intensity
        if steady <= 0 or steady == float("inf"):
            steady = self._estimator.params.mu
        ratio = min(intensity / steady, _MAX_INTENSITY_RATIO) if steady > 0 else 1.0

        # 2. Spread (full, in bps)
        spread_bps = cfg.base_spread_bps * (1.0 + cfg.intensity_scale * ratio)

        # 3. Clamp
        spread_bps = max(cfg.min_spread_bps, min(cfg.max_spread_bps, spread_bps))

        # Convert bps to price units: 1 bp = 0.01% of mid
        half_spread = mid_price * (spread_bps / 2.0) / 10_000.0

        # 4. Realised volatility (std of log returns)
        vol = self._realised_vol()

        # 5. Reservation price adjustment: gamma * inventory * vol^2
        # Avellaneda-Stoikov (2008): reservation price = S - gamma*q*sigma^2
        # Both bid and ask shift by the same reservation_adj, creating
        # inventory skew — positive inventory lowers both quotes to
        # encourage selling, negative raises both to encourage buying.
        reservation_adj = cfg.gamma * inventory * (vol**2)

        # 6. Bid / ask
        bid = mid_price - reservation_adj - half_spread
        ask = mid_price - reservation_adj + half_spread

        return HawkesQuote(
            bid=bid,
            ask=ask,
            spread_bps=spread_bps,
            hawkes_intensity=intensity,
            inventory_skew=reservation_adj,
            timestamp=ts,
        )

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def current_intensity(self) -> float:
        """Delegate to the underlying Hawkes estimator (at *now*)."""
        return self._estimator.current_intensity(t=time.monotonic())

    @property
    def config(self) -> HawkesMMConfig:
        return self._config

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _realised_vol(self) -> float:
        """Trailing realised volatility from price history.

        Returns 0.0 when fewer than 2 observations are available (no
        skew applied).
        """
        if len(self._prices) < 2:
            return 0.0
        prices = np.array(self._prices)
        returns = np.diff(prices) / prices[:-1]
        return float(np.std(returns))
