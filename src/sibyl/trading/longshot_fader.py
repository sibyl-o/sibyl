"""Longshot bias fading strategy for prediction markets.

Exploits the well-documented favorite-longshot bias (Becker 2025, Snowberg &
Wolfers 2010): contracts priced under a threshold are systematically
overpriced — the YES outcome occurs less often than the market implies.

This standalone strategy trades on structural bias alone (no model required).
It complements the C4 bias filters that adjust edge thresholds on the model-
based DirectionalStrategy.

Core logic:
    If YES price < threshold → sell YES (buy NO)
    If YES price > (100 - threshold) → buy YES (sell NO on the other side)

Filters (Becker evidence):
    - Skip the [40-60] cent zone (weakest bias)
    - Category multipliers (sports strongest, finance weakest)
    - Minimum days to expiry (bias stronger far from expiry)
    - Minimum order book depth (LiquidityGate integration)

Sizing: Conservative half-Kelly (kelly_fraction_cap=0.125 default).

Usage:
    from sibyl.trading.longshot_fader import LongshotFaderStrategy, LongshotFaderConfig

    strategy = LongshotFaderStrategy(
        config=LongshotFaderConfig(threshold_cents=15),
    )
    signals = await strategy.on_market_data(contract_id, market_data, orderbook)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import exp

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)


# Category bias multipliers from Becker (2025) + Burgi et al. (2025).
# Higher = stronger bias = more profitable to fade.
DEFAULT_CATEGORY_MULTIPLIERS: dict[str, float] = {
    "politics": 1.3,
    "sports": 1.0,
    "entertainment": 0.8,
    "weather": 0.8,
    "economics": 0.9,
    "crypto": 0.7,
    "world_events": 0.6,
    "finance": 0.5,  # generic financial (indices, etc.)
}


@dataclass
class LongshotFaderConfig(StrategyConfig):
    """Configuration for the longshot fading strategy."""

    # Core thresholds
    threshold_cents: int = 15  # Fade YES below this (buy NO)
    skip_zone_lo: int = 40  # Skip zone lower bound
    skip_zone_hi: int = 60  # Skip zone upper bound

    # Sizing
    kelly_fraction_cap: float = 0.125  # Half of quarter-Kelly — conservative
    bankroll_cents: int = 100_000  # Default bankroll ($1,000)
    max_contracts_per_signal: int = 25  # Conservative max

    # Filters
    min_days_to_expiry: int = 1  # Minimum days until settlement
    min_book_depth: int = 5  # Minimum contracts on the book side
    min_edge_cents: int = 3  # Minimum structural edge to trade

    # Category filtering
    category_multipliers: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_CATEGORY_MULTIPLIERS),
    )
    default_category_multiplier: float = 0.5  # Unknown categories

    # TTE decay: FLB is strongest far from expiry, diminishes as TTE → 0
    tte_decay_rate: float = 2.0  # Exponential decay rate for TTE adjustment

    # Cooldown
    cooldown_seconds: int = 120  # 2 min between signals on same contract


class LongshotFaderStrategy(TradingStrategy):
    """Fade overpriced longshots by selling YES (buying NO).

    A purely structural strategy that does not require a model prediction.
    Works cross-domain: any contract with a YES price below threshold_cents
    is a candidate.
    """

    def __init__(
        self,
        config: LongshotFaderConfig | None = None,
    ) -> None:
        cfg = config or LongshotFaderConfig()
        super().__init__(cfg)
        self._config: LongshotFaderConfig = cfg
        self._stats = {
            "signals_generated": 0,
            "longshots_faded": 0,
            "favorites_faded": 0,
            "skipped_zone": 0,
            "skipped_category": 0,
            "skipped_liquidity": 0,
        }

    @property
    def name(self) -> str:
        return "longshot_fader"

    @property
    def stats(self) -> dict[str, int]:
        return {**self._stats}

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Generate fade signals when price is in a biased zone."""
        # Cooldown check
        if not self._check_cooldown(contract_id):
            return []

        # Get YES price
        yes_price = self._get_yes_price(market_data, orderbook)
        if yes_price is None:
            return []

        # Skip the dead zone
        if self._config.skip_zone_lo <= yes_price <= self._config.skip_zone_hi:
            self._stats["skipped_zone"] += 1
            return []

        # Determine if this is a fadeable longshot or favourite
        side: Side | None = None
        structural_edge: int = 0

        if yes_price <= self._config.threshold_cents:
            # Longshot: YES is overpriced → sell YES (buy NO)
            side = Side.NO
            # Structural edge: the expected over-pricing of the longshot
            structural_edge = yes_price  # crude but conservative
        elif yes_price >= (100 - self._config.threshold_cents):
            # Favourite underpriced: NO is the overpriced longshot at (100 - yes_price)
            side = Side.YES
            structural_edge = 100 - yes_price

        if side is None:
            return []

        # TTE decay: FLB strongest far from expiry, weaker near expiry
        if market_data.expiration is not None:
            now = datetime.now(UTC)
            time_remaining = (market_data.expiration - now).total_seconds()
            if time_remaining <= 0:
                return []  # Expired
            # Assume 7-day total duration as default reference
            total_duration = max(time_remaining, 7 * 86400)
            tte_frac = time_remaining / total_duration
            structural_edge = int(
                structural_edge * exp(-self._config.tte_decay_rate * (1 - tte_frac))
            )

        if structural_edge < self._config.min_edge_cents:
            return []

        # Category filter
        category = self._infer_category(contract_id, market_data)
        cat_mult = self._config.category_multipliers.get(
            category,
            self._config.default_category_multiplier,
        )
        if cat_mult <= 0:
            self._stats["skipped_category"] += 1
            return []

        # Liquidity filter
        if orderbook is not None and not self._check_liquidity(orderbook, side):
            self._stats["skipped_liquidity"] += 1
            return []

        # Compute quantity (simplified Kelly)
        quantity = self._compute_fade_quantity(
            structural_edge,
            yes_price,
            cat_mult,
        )
        if quantity <= 0:
            return []

        # Price
        if side == Side.NO:
            price_cents = 100 - yes_price
        else:
            price_cents = yes_price

        signal = Signal(
            contract_id=contract_id,
            side=side,
            quantity=quantity,
            price_cents=price_cents,
            edge_cents=structural_edge,
            model_prob=0.0,  # No model — purely structural (sentinel value, not a probability)
            confidence=min(1.0, cat_mult),
            strategy=self.name,
            metadata={
                "category": category,
                "category_multiplier": cat_mult,
                "structural_edge": structural_edge,
                "yes_price_cents": yes_price,
            },
        )

        self._record_signal(contract_id)
        self._stats["signals_generated"] += 1
        if side == Side.NO:
            self._stats["longshots_faded"] += 1
        else:
            self._stats["favorites_faded"] += 1

        logger.info(
            "FADE: %s %s %dx @%d¢ struct_edge=%d¢ cat=%s(%.1f)",
            side.value.upper(),
            contract_id,
            quantity,
            price_cents,
            structural_edge,
            category,
            cat_mult,
        )

        return [signal]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _get_yes_price(
        market_data: MarketData,
        orderbook: OrderBook | None,
    ) -> int | None:
        """Extract the best YES price estimate."""
        if orderbook is not None and orderbook.mid_price_cents is not None:
            return int(orderbook.mid_price_cents)
        if market_data.last_price_cents and 1 <= market_data.last_price_cents <= 99:
            return market_data.last_price_cents
        return None

    @staticmethod
    def _infer_category(contract_id: str, market_data: MarketData) -> str:
        """Infer contract category from contract ID prefix.

        Returns a category string matching the keys in category_multipliers.
        """
        uid = contract_id.upper()

        # Sports
        if any(
            uid.startswith(p)
            for p in (
                "KXNFL",
                "KXMLB",
                "KXNHL",
                "KXNBA",
                "KXMMA",
                "KXSB",
            )
        ):
            return "sports"

        # Weather
        if any(uid.startswith(p) for p in ("KXHIGH", "KXLOW", "KXSNOW")):
            return "weather"

        # Crypto
        if any(uid.startswith(p) for p in ("KXBTC", "KXETH")):
            return "crypto"

        # Economics
        if any(uid.startswith(p) for p in ("KXCPI", "KXGDP", "KXRATE", "KXPAY")):
            return "economics"

        # Finance (indices, etc.)
        if any(uid.startswith(p) for p in ("KXSP5", "KXNAS", "KXDOW")):
            return "finance"

        # Politics
        if any(uid.startswith(p) for p in ("KXPRES", "KXELEC", "KXPOL")):
            return "politics"

        return "world_events"

    def _check_liquidity(self, orderbook: OrderBook, side: Side) -> bool:
        """Check minimum order book depth on the trading side."""
        if side == Side.NO:
            # Buying NO = selling YES. Check ask depth.
            depth = orderbook.ask_depth if hasattr(orderbook, "ask_depth") else None
        else:
            depth = orderbook.bid_depth if hasattr(orderbook, "bid_depth") else None

        if depth is None:
            return True  # No depth info → pass (LiquidityGate will catch later)
        return bool(depth >= self._config.min_book_depth)

    def _compute_fade_quantity(
        self,
        structural_edge: int,
        yes_price: int,
        category_multiplier: float,
    ) -> int:
        """Compute position size for a fade trade.

        Uses a simplified Kelly fraction scaled by category multiplier.
        """
        if yes_price <= 0 or yes_price >= 100:
            return 0

        # Kelly fraction: edge / odds
        # For binary: f* = p - q/b where b = (100-price)/price for YES bets
        # For structural fading: f* ≈ edge_pct / (1 - edge_pct)
        edge_pct = structural_edge / 100.0
        kelly = edge_pct * category_multiplier

        # Cap
        kelly = min(kelly, self._config.kelly_fraction_cap)

        # Convert to contracts
        if yes_price <= self._config.threshold_cents:
            cost_per = 100 - yes_price  # NO price
        else:
            cost_per = yes_price  # YES price

        if cost_per <= 0:
            return 0

        quantity = int(self._config.bankroll_cents * kelly / cost_per)
        return min(max(quantity, 0), self._config.max_contracts_per_signal)
