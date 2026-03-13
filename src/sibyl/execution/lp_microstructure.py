"""LP microstructure analysis for prediction markets.

Models prediction market makers as underwriters rather than traditional
liquidity providers. Decomposes trade-level data into:

- **Effective spread**: What LPs charge per trade (2 * |price - midpoint|).
- **Realized spread**: What LPs actually capture after adverse selection
  (2 * |price - future_midpoint|). Lower than effective when informed
  traders move the market against the LP.
- **Adverse selection**: The gap (effective - realized) that informed
  traders extract from LPs.
- **Inventory risk**: Volatility of LP position changes, exponentially
  weighted to emphasize recent flow.
- **LP profitability**: Mean PnL per trade from the LP's perspective.
- **Information share**: Fraction of midpoint variance explained by
  trade direction (R-squared of midpoint changes on trade indicators).

All prices are in cents (1-99 = 1-99% implied probability), consistent
with the Sibyl convention of integer cent prices for prediction markets.

Usage::

    analyzer = LPMicrostructureAnalyzer(LPMicroConfig(window_size=100))
    result = analyzer.analyze(trades)
    print(f"Adverse selection: {result.adverse_selection_bps:.1f} bps")

References:
    Huang, R.D. & Stoll, H.R. (1997). "The Components of the Bid-Ask
    Spread: A General Approach." Review of Financial Studies, 10(4).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LPMicroConfig:
    """Configuration for LP microstructure analysis.

    Attributes:
        window_size: Number of trades for rolling estimation.
        min_observations: Minimum trades required before analysis.
        adverse_selection_method: Decomposition method
            ("trade_direction" or "price_impact").
        inventory_decay: Exponential decay for inventory tracking.
    """

    window_size: int = 100
    min_observations: int = 30
    adverse_selection_method: str = "trade_direction"
    inventory_decay: float = 0.95


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass
class LPAnalysis:
    """Result of LP microstructure analysis.

    Attributes:
        effective_spread_bps: Effective spread in basis points.
        realized_spread_bps: Realized spread in basis points.
        adverse_selection_bps: Adverse selection component (effective - realized).
        inventory_risk: Exponentially-weighted std of position changes.
        lp_pnl_per_trade: Mean PnL per trade from LP perspective (cents).
        n_trades: Number of trades analyzed.
        information_share: R-squared of midpoint changes on trade direction.
    """

    effective_spread_bps: float
    realized_spread_bps: float
    adverse_selection_bps: float
    inventory_risk: float
    lp_pnl_per_trade: float
    n_trades: int
    information_share: float


# ---------------------------------------------------------------------------
# Analyzer
# ---------------------------------------------------------------------------


class LPMicrostructureAnalyzer:
    """LP microstructure analyzer for prediction market trades.

    Analyzes trade-level data to decompose LP economics into effective
    spread, realized spread, adverse selection, inventory risk, and
    information share components.

    Trades are dicts with keys:
        - price (int): execution price in cents (1-99)
        - midpoint (int): midpoint at time of trade in cents
        - side (int): +1 for buy, -1 for sell
        - quantity (int): number of contracts
        - future_midpoint (int): midpoint 5 trades later in cents
    """

    def __init__(self, config: LPMicroConfig | None = None) -> None:
        self._config = config or LPMicroConfig()

    def analyze(self, trades: list[dict]) -> LPAnalysis:
        """Run full LP microstructure analysis on a list of trades.

        Args:
            trades: List of trade dicts (see class docstring for schema).

        Returns:
            LPAnalysis with all computed metrics.

        Raises:
            ValueError: If len(trades) < min_observations.
        """
        if len(trades) < self._config.min_observations:
            raise ValueError(
                f"Need at least {self._config.min_observations} trades, "
                f"got {len(trades)}"
            )

        # Limit to window_size most recent trades
        recent = trades[-self._config.window_size :]

        prices = np.array([t["price"] for t in recent], dtype=np.float64)
        midpoints = np.array([t["midpoint"] for t in recent], dtype=np.float64)
        sides = np.array([t["side"] for t in recent], dtype=np.float64)
        quantities = np.array([t["quantity"] for t in recent], dtype=np.float64)
        future_midpoints = np.array(
            [t["future_midpoint"] for t in recent], dtype=np.float64
        )

        eff_spread = self.effective_spread(prices, midpoints, sides)
        real_spread = self.realized_spread(prices, midpoints, sides, future_midpoints)
        as_component = self.adverse_selection_component(eff_spread, real_spread)

        positions = np.cumsum(sides * quantities)
        inv_risk = self.inventory_risk(positions)

        lp_pnl = self.lp_profitability(recent)

        midpoint_changes = np.diff(midpoints)
        trade_dirs = sides[:-1]  # align with midpoint changes
        info_share = self.information_share(midpoint_changes, trade_dirs)

        return LPAnalysis(
            effective_spread_bps=eff_spread,
            realized_spread_bps=real_spread,
            adverse_selection_bps=as_component,
            inventory_risk=inv_risk,
            lp_pnl_per_trade=lp_pnl,
            n_trades=len(recent),
            information_share=info_share,
        )

    def effective_spread(
        self,
        prices: np.ndarray,
        midpoints: np.ndarray,
        sides: np.ndarray,
    ) -> float:
        """Compute effective spread in basis points.

        Effective spread = 2 * mean(side * (price - midpoint)),
        expressed in basis points relative to the mean midpoint.
        """
        raw = 2.0 * np.mean(sides * (prices - midpoints))
        mean_mid = np.mean(midpoints)
        if mean_mid == 0:
            return 0.0
        return float(raw / mean_mid * 10_000)

    def realized_spread(
        self,
        prices: np.ndarray,
        midpoints: np.ndarray,
        sides: np.ndarray,
        future_midpoints: np.ndarray,
    ) -> float:
        """Compute realized spread in basis points.

        Realized spread = 2 * mean(side * (price - future_midpoint)),
        expressed in basis points relative to the mean midpoint.
        This is what the LP actually captures after price moves.
        """
        raw = 2.0 * np.mean(sides * (prices - future_midpoints))
        mean_mid = np.mean(midpoints)
        if mean_mid == 0:
            return 0.0
        return float(raw / mean_mid * 10_000)

    def adverse_selection_component(
        self, effective: float, realized: float
    ) -> float:
        """Compute adverse selection component.

        AS = effective_spread - realized_spread.
        Positive means informed traders are extracting value from LPs.
        """
        return effective - realized

    def inventory_risk(self, positions: np.ndarray) -> float:
        """Compute exponentially-weighted std of position series.

        Uses the configured inventory_decay to weight recent positions
        more heavily.
        """
        n = len(positions)
        if n < 2:
            return 0.0

        decay = self._config.inventory_decay
        weights = np.array([decay ** (n - 1 - i) for i in range(n)])
        weights /= weights.sum()

        weighted_mean = float(np.sum(weights * positions))
        weighted_var = float(np.sum(weights * (positions - weighted_mean) ** 2))
        return float(np.sqrt(weighted_var))

    def lp_profitability(self, trades: list[dict]) -> float:
        """Compute mean PnL per trade from the LP's perspective.

        LP PnL = mean(side * (future_midpoint - price)).
        Negative means LP is profitable (they sold high / bought low).
        """
        pnls = [
            t["side"] * (t["future_midpoint"] - t["price"]) for t in trades
        ]
        return float(np.mean(pnls))

    def information_share(
        self,
        midpoint_changes: np.ndarray,
        trade_directions: np.ndarray,
    ) -> float:
        """Compute information share as R-squared.

        Regresses midpoint changes on trade direction indicator.
        R-squared measures what fraction of price discovery comes
        from trade flow.

        Returns:
            Float in [0, 1]. High values indicate informed flow
            drives price discovery.
        """
        n = len(midpoint_changes)
        if n < 2:
            return 0.0

        # Ensure arrays are aligned
        m = min(len(midpoint_changes), len(trade_directions))
        y = midpoint_changes[:m].astype(np.float64)
        x = trade_directions[:m].astype(np.float64)

        ss_tot = float(np.sum((y - np.mean(y)) ** 2))
        if ss_tot == 0:
            return 0.0

        # OLS: y = alpha + beta * x
        x_mean = np.mean(x)
        y_mean = np.mean(y)
        cov_xy = np.mean((x - x_mean) * (y - y_mean))
        var_x = np.mean((x - x_mean) ** 2)

        if var_x == 0:
            return 0.0

        beta = cov_xy / var_x
        alpha = y_mean - beta * x_mean
        y_hat = alpha + beta * x
        ss_res = float(np.sum((y - y_hat) ** 2))

        r_squared = 1.0 - ss_res / ss_tot
        return float(max(0.0, min(1.0, r_squared)))
