"""Liquidity gate risk layer — blocks or scales trades on illiquid order books.

Hard-blocks signals when:
    - Spread exceeds max_spread_pct of mid price
    - Best-level depth is below min_depth_contracts

Soft-scales signals when:
    - Spread is above scale_threshold_pct but below max_spread_pct

Always approves (with scale=1.0) when no order book is provided — this allows
paper trading and backtesting to proceed without real market data.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sibyl.markets.base import OrderBook
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


@dataclass
class LiquidityConfig:
    """Thresholds for the liquidity gate."""

    max_spread_pct: float = 0.15  # Block if spread > 15% of mid
    min_depth_contracts: int = 10  # Block if best level < 10 contracts
    scale_threshold_pct: float = 0.08  # Scale down if spread > 8% of mid
    scale_factor: float = 0.5  # Reduce to 50% when scaling
    polymarket_volume_discount: float = 0.5  # Treat Polymarket volume as 50% real
    enforce: bool = True

    def __post_init__(self) -> None:
        if self.max_spread_pct <= 0:
            raise ValueError(f"max_spread_pct must be > 0, got {self.max_spread_pct}")
        if self.scale_threshold_pct < 0:
            raise ValueError(f"scale_threshold_pct must be >= 0, got {self.scale_threshold_pct}")
        if self.scale_threshold_pct >= self.max_spread_pct:
            raise ValueError(
                f"scale_threshold_pct ({self.scale_threshold_pct}) must be < "
                f"max_spread_pct ({self.max_spread_pct})"
            )
        if not (0 < self.scale_factor <= 1):
            raise ValueError(f"scale_factor must be in (0, 1], got {self.scale_factor}")
        if self.min_depth_contracts < 0:
            raise ValueError(f"min_depth_contracts must be >= 0, got {self.min_depth_contracts}")


@dataclass
class LiquidityCheckResult:
    """Result from the liquidity gate check."""

    approved: bool
    reason: str = ""
    spread_pct: float = 0.0
    bid_depth: int = 0
    ask_depth: int = 0
    scaled: bool = False
    scale: float = 1.0


class LiquidityGate:
    """Pre-trade liquidity gate: block or scale based on order book quality."""

    def __init__(self, config: LiquidityConfig | None = None) -> None:
        self.config = config or LiquidityConfig()

    def check(
        self,
        signal: Signal,
        orderbook: OrderBook | None = None,
        exchange: str | None = None,
    ) -> LiquidityCheckResult:
        """Evaluate order book liquidity for a trade signal.

        Args:
            signal: The trade signal to validate.
            orderbook: Current order book snapshot. None = pass-through.

        Returns:
            LiquidityCheckResult with approval status and diagnostics.
        """
        if not self.config.enforce:
            return LiquidityCheckResult(approved=True, reason="liquidity_gate_disabled")

        # No order book available — pass through (paper trading, backtesting)
        if orderbook is None:
            return LiquidityCheckResult(approved=True, reason="no_orderbook")

        # No quotes — pass through (pre-market, no liquidity data)
        bid = orderbook.best_bid_cents
        ask = orderbook.best_ask_cents
        if bid is None or ask is None:
            return LiquidityCheckResult(approved=True, reason="no_quotes")

        mid = orderbook.mid_price_cents
        if mid is None or mid <= 0:
            return LiquidityCheckResult(
                approved=False,
                reason="zero_mid_price",
                spread_pct=1.0,
            )

        # Compute spread as fraction of mid
        spread_cents = ask - bid
        spread_pct = spread_cents / mid

        # Depth at best level
        bid_depth = orderbook.yes_bids[0].quantity if orderbook.yes_bids else 0
        ask_depth = orderbook.yes_asks[0].quantity if orderbook.yes_asks else 0
        best_depth = min(bid_depth, ask_depth)

        # Apply Polymarket wash trading volume discount
        if exchange == "polymarket":
            effective_depth = int(best_depth * self.config.polymarket_volume_discount)
        else:
            effective_depth = best_depth

        base = LiquidityCheckResult(
            approved=True,
            spread_pct=round(spread_pct, 4),
            bid_depth=bid_depth,
            ask_depth=ask_depth,
        )

        # Hard block: spread too wide
        if spread_pct > self.config.max_spread_pct:
            base.approved = False
            base.reason = f"spread_too_wide ({spread_pct:.1%} > {self.config.max_spread_pct:.0%})"
            logger.info(
                "Liquidity block: %s spread=%.1f%% > %.0f%%",
                signal.contract_id,
                spread_pct * 100,
                self.config.max_spread_pct * 100,
            )
            return base

        # Hard block: book too thin
        if effective_depth < self.config.min_depth_contracts:
            base.approved = False
            base.reason = f"thin_book (depth={best_depth} < {self.config.min_depth_contracts})"
            logger.info(
                "Liquidity block: %s depth=%d < %d",
                signal.contract_id,
                best_depth,
                self.config.min_depth_contracts,
            )
            return base

        # Soft scale: moderate spread — linear interpolation from 1.0 to scale_factor
        if spread_pct > self.config.scale_threshold_pct:
            base.scaled = True
            spread_range = self.config.max_spread_pct - self.config.scale_threshold_pct
            if spread_range > 0:
                t = (spread_pct - self.config.scale_threshold_pct) / spread_range
                base.scale = 1.0 - t * (1.0 - self.config.scale_factor)
            else:
                base.scale = self.config.scale_factor
            base.reason = (
                f"moderate_spread ({spread_pct:.1%} > {self.config.scale_threshold_pct:.0%}, "
                f"scale={base.scale:.2f})"
            )
            return base

        base.reason = "liquid"
        return base
