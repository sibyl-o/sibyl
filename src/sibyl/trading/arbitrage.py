"""
Cross-market arbitrage strategy for prediction markets.

Scans YES + NO contract pairs for guaranteed-profit opportunities:

    If YES_price + NO_price < 100c → buy both sides → guaranteed profit
    If YES_price + NO_price > 100c → (rare, sell both if possible)

Example: YES@47 + NO@48 = 95c → 5c guaranteed profit per pair.

Inspired by Account88888 on Polymarket: 11,000+ trades, 99% win rate,
$152K/week from automated cross-market arbitrage on BTC contracts.

This strategy requires NO prediction model — it's pure price mechanics.
It works on any binary contract market (crypto, politics, sports, weather).

Usage:
    from sibyl.trading.arbitrage import ArbitrageStrategy, ArbitrageConfig

    strategy = ArbitrageStrategy(config=ArbitrageConfig(min_edge_cents=3))
    signals = await strategy.on_market_data(contract_id, market_data, orderbook)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)


@dataclass
class ArbitrageConfig(StrategyConfig):
    """Configuration for cross-market arbitrage.

    The minimum edge should account for exchange fees. Kalshi charges
    ~1c per contract on each side, so min_edge_cents=3 gives 1c net profit.
    """

    min_edge_cents: int = 3  # Minimum guaranteed profit per pair
    max_contracts_per_signal: int = 100  # Max contracts per side
    cooldown_seconds: int = 10  # Fast — arb opportunities are fleeting
    max_position_per_contract: int = 500  # Cap total position per contract


@dataclass
class ContractPair:
    """A YES/NO pair for the same event, tracked for arbitrage."""

    contract_id: str
    yes_price_cents: int | None = None
    no_price_cents: int | None = None
    yes_quantity: int = 0  # Available quantity at yes_price
    no_quantity: int = 0  # Available quantity at no_price
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def combined_cost(self) -> int | None:
        """Total cost to buy both YES and NO."""
        if self.yes_price_cents is not None and self.no_price_cents is not None:
            return self.yes_price_cents + self.no_price_cents
        return None

    @property
    def edge_cents(self) -> int | None:
        """Guaranteed profit per pair. Positive = arb exists."""
        cost = self.combined_cost
        if cost is not None:
            return 100 - cost  # Payout is always 100c
        return None


class ArbitrageStrategy(TradingStrategy):
    """Cross-market arbitrage: buy YES + NO when combined < 100c.

    Tracks price pairs for each contract and generates signals when
    the combined cost drops below 100c minus the minimum edge.

    Each on_market_data() call updates the price pair and checks for
    arbitrage opportunities. Returns 0 or 2 signals (one for each side).
    """

    def __init__(self, config: ArbitrageConfig | None = None):
        cfg = config or ArbitrageConfig()
        super().__init__(cfg)
        self._config: ArbitrageConfig = cfg
        self._pairs: dict[str, ContractPair] = {}

        self._stats = {
            "opportunities_found": 0,
            "signals_generated": 0,
            "total_edge_cents": 0,
        }

    @property
    def name(self) -> str:
        return "arbitrage"

    @property
    def stats(self) -> dict:
        return {**self._stats, "tracked_pairs": len(self._pairs)}

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Check for arbitrage opportunities on this contract.

        Updates the price pair and checks if YES + NO < (100 - min_edge).
        Returns two signals (YES buy + NO buy) if an opportunity exists.
        """
        if not self._check_cooldown(contract_id):
            return []

        # Update price tracking
        pair = self._update_pair(contract_id, market_data, orderbook)
        if pair.edge_cents is None:
            return []

        # Check for arbitrage
        if pair.edge_cents < self._config.min_edge_cents:
            return []

        # Opportunity found!
        self._stats["opportunities_found"] += 1

        # Compute quantity: limited by availability on both sides
        quantity = min(
            pair.yes_quantity,
            pair.no_quantity,
            self._config.max_contracts_per_signal,
        )
        if quantity <= 0:
            return []

        edge = pair.edge_cents
        self._stats["total_edge_cents"] += edge * quantity

        # Prices guaranteed non-None since edge_cents is not None.
        # The `or 0` fallback is a defensive guard — if edge_cents
        # was computed, both prices must have been valid integers.
        # A zero price would produce a degenerate Signal but the
        # executor would reject it on price validation.
        yes_price = pair.yes_price_cents or 0
        no_price = pair.no_price_cents or 0

        # Generate both sides
        signals = [
            Signal(
                contract_id=contract_id,
                side=Side.YES,
                quantity=quantity,
                price_cents=yes_price,
                edge_cents=edge,
                model_prob=yes_price / 100.0,  # Implied prob
                confidence=1.0,  # Arbitrage is certain
                strategy=self.name,
            ),
            Signal(
                contract_id=contract_id,
                side=Side.NO,
                quantity=quantity,
                price_cents=no_price,
                edge_cents=edge,
                model_prob=no_price / 100.0,
                confidence=1.0,
                strategy=self.name,
            ),
        ]

        self._stats["signals_generated"] += 2
        self._record_signal(contract_id)

        logger.info(
            "ARB %s: YES@%d + NO@%d = %d¢ (edge=%d¢, qty=%d)",
            contract_id,
            pair.yes_price_cents,
            pair.no_price_cents,
            pair.combined_cost,
            edge,
            quantity,
        )

        return signals

    def _update_pair(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None,
    ) -> ContractPair:
        """Update price pair from market data."""
        pair = self._pairs.get(contract_id, ContractPair(contract_id=contract_id))

        if orderbook is not None:
            # Best ask prices are what we'd pay to buy
            if orderbook.yes_asks:
                pair.yes_price_cents = orderbook.yes_asks[0].price_cents
                pair.yes_quantity = orderbook.yes_asks[0].quantity
            # NO ask = YES bid side (100 - yes_bid = no_ask)
            if orderbook.yes_bids:
                pair.no_price_cents = 100 - orderbook.yes_bids[0].price_cents
                pair.no_quantity = orderbook.yes_bids[0].quantity
        else:
            # Fall back to market data — cap quantity since depth is unknown
            fallback_qty = self._config.max_contracts_per_signal // 4
            if market_data.yes_ask_cents and 1 <= market_data.yes_ask_cents <= 99:
                pair.yes_price_cents = market_data.yes_ask_cents
                pair.yes_quantity = fallback_qty
            if market_data.yes_bid_cents and 1 <= market_data.yes_bid_cents <= 99:
                pair.no_price_cents = 100 - market_data.yes_bid_cents
                pair.no_quantity = fallback_qty

        pair.updated_at = datetime.now(UTC)
        self._pairs[contract_id] = pair
        return pair
