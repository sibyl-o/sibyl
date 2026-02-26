"""L2 order book shape features.

Extracts microstructure features from the limit order book (LOB) snapshot:

- **Depth imbalance**: Asymmetry between bid and ask depth at top N levels.
  Strong imbalance predicts short-term price movement (Cont, Kukanov & Stoikov, 2014).
- **Book slope**: Rate at which depth decays away from the best level.
  Steeper slope = thinner book = higher slippage risk.
- **Book curvature**: Second-order shape of the depth profile.
  Concave (negative curvature) = depth concentrated near best level.

These features operate on *snapshots* (``OrderBook`` from ``markets/base.py``),
not time series.  They complement the time-series liquidity features in
``liquidity_features.py`` (Amihud illiquidity, Roll spread).

Usage::

    extractor = LOBFeatureExtractor(n_levels=5)
    features = extractor.extract(orderbook)
    # {"lob_depth_imbalance": 0.35, "lob_book_slope": -0.12, "lob_book_curvature": 0.04}
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

from sibyl.markets.base import OrderBook

logger = logging.getLogger(__name__)


@dataclass
class LOBFeatureConfig:
    """Configuration for LOB feature extraction."""

    n_levels: int = 5  # number of price levels to consider on each side

    def __post_init__(self) -> None:
        if self.n_levels < 2:
            raise ValueError(f"n_levels must be >= 2, got {self.n_levels}")


class LOBFeatureExtractor:
    """Extract microstructure features from L2 order book snapshots.

    Designed for prediction market order books where prices are in cents
    (1-99) and quantities represent contract lots.
    """

    def __init__(self, config: LOBFeatureConfig | None = None) -> None:
        self._config = config or LOBFeatureConfig()

    def feature_names(self) -> list[str]:
        """Return ordered list of feature names produced by this extractor."""
        return [
            "lob_depth_imbalance",
            "lob_book_slope",
            "lob_book_curvature",
        ]

    def extract(self, orderbook: OrderBook) -> dict[str, float]:
        """Compute LOB shape features from an order book snapshot.

        Args:
            orderbook: L2 order book with sorted bid/ask levels.

        Returns:
            Dict of 3 feature names to float values. NaN for features
            that cannot be computed from the available depth.
        """
        nan = float("nan")
        result: dict[str, float] = {
            "lob_depth_imbalance": nan,
            "lob_book_slope": nan,
            "lob_book_curvature": nan,
        }

        n = self._config.n_levels
        bids = orderbook.yes_bids[:n]
        asks = orderbook.yes_asks[:n]

        # Depth imbalance: (bid_depth - ask_depth) / (bid_depth + ask_depth)
        bid_depth = sum(lvl.quantity for lvl in bids)
        ask_depth = sum(lvl.quantity for lvl in asks)
        total_depth = bid_depth + ask_depth

        if total_depth > 0:
            result["lob_depth_imbalance"] = (bid_depth - ask_depth) / total_depth

        # Book slope and curvature require at least 2 levels on one side
        bid_quantities = [float(lvl.quantity) for lvl in bids]
        ask_quantities = [float(lvl.quantity) for lvl in asks]

        slope = self._compute_slope(bid_quantities, ask_quantities)
        if slope is not None:
            result["lob_book_slope"] = slope

        curvature = self._compute_curvature(bid_quantities, ask_quantities)
        if curvature is not None:
            result["lob_book_curvature"] = curvature

        return result

    @staticmethod
    def _compute_slope(
        bid_quantities: list[float],
        ask_quantities: list[float],
    ) -> float | None:
        """Compute average depth decay rate across bid and ask sides.

        Slope is the average linear regression coefficient of
        log(quantity) on level index.  Negative slope = depth decreases
        away from best level (normal).  Positive = depth increases
        (inverted book).

        Returns None if insufficient data (< 2 levels on both sides).
        """
        slopes: list[float] = []

        for quantities in (bid_quantities, ask_quantities):
            if len(quantities) < 2:
                continue
            # Filter out zero-quantity levels
            valid = [(i, q) for i, q in enumerate(quantities) if q > 0]
            if len(valid) < 2:
                continue
            x = np.array([v[0] for v in valid], dtype=np.float64)
            y = np.log(np.array([v[1] for v in valid], dtype=np.float64))
            # Simple OLS slope: cov(x,y) / var(x)
            x_var = float(np.var(x))
            if x_var > 0:
                slope = float(np.cov(x, y, ddof=0)[0, 1] / x_var)
                slopes.append(slope)

        if not slopes:
            return None
        return float(np.mean(slopes))

    @staticmethod
    def _compute_curvature(
        bid_quantities: list[float],
        ask_quantities: list[float],
    ) -> float | None:
        """Compute average second-derivative of the depth profile.

        Uses a quadratic fit of quantity on level index.  The curvature
        (second-order coefficient) tells us whether depth is concentrated
        near best (concave, negative) or spread out (convex, positive).

        Returns None if insufficient data (< 3 levels on both sides).
        """
        curvatures: list[float] = []

        for quantities in (bid_quantities, ask_quantities):
            if len(quantities) < 3:
                continue
            x = np.arange(len(quantities), dtype=np.float64)
            y = np.array(quantities, dtype=np.float64)
            # Quadratic fit: y = a*x^2 + b*x + c
            # curvature = 2*a
            try:
                coeffs = np.polyfit(x, y, 2)
                curvatures.append(2.0 * float(coeffs[0]))
            except (np.linalg.LinAlgError, ValueError):
                continue

        if not curvatures:
            return None
        return float(np.mean(curvatures))
