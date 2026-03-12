"""Intra-market micro-arbitrage strategy.

Detects when YES ask + NO ask < 100 cents on the same exchange, creating a
risk-free arbitrage opportunity (buy both sides -> guaranteed $1 at
settlement minus fees).

Usage::

    strategy = IntraMarketMicroArbStrategy(config=MicroArbConfig())
    signals = await strategy.on_market_data("KXBTC-...", market_data, orderbook)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)


@dataclass
class MicroArbConfig(StrategyConfig):
    """Configuration for intra-market micro-arbitrage."""

    min_arb_edge_cents: int = 2  # Minimum edge after fees to execute
    max_contracts_per_arb: int = 20  # Max contracts per side
    fee_per_contract_cents: int = 1  # Per-side fee assumption

    def __post_init__(self) -> None:
        if self.min_arb_edge_cents < 0:
            raise ValueError(f"min_arb_edge_cents must be >= 0, got {self.min_arb_edge_cents}")


class IntraMarketMicroArbStrategy(TradingStrategy):
    """Detect and trade YES+NO < $1 arbitrage on a single exchange."""

    def __init__(self, config: MicroArbConfig | None = None) -> None:
        cfg = config or MicroArbConfig()
        super().__init__(cfg)
        self._config: MicroArbConfig = cfg

    @property
    def name(self) -> str:
        return "microarb"

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Detect micro-arb opportunities from order book."""
        if orderbook is None:
            return []

        yes_ask = orderbook.yes_asks[0].price_cents if orderbook.yes_asks else None
        yes_bid = orderbook.yes_bids[0].price_cents if orderbook.yes_bids else None
        if yes_ask is None or yes_bid is None:
            return []

        # NO ask = 100 - YES bid (binary market identity)
        no_ask = 100 - yes_bid
        total_cost = yes_ask + no_ask + 2 * self._config.fee_per_contract_cents
        arb_edge = 100 - total_cost

        if arb_edge < self._config.min_arb_edge_cents:
            return []

        yes_depth = orderbook.yes_asks[0].quantity if orderbook.yes_asks else 0
        bid_depth = orderbook.yes_bids[0].quantity if orderbook.yes_bids else 0
        quantity = min(yes_depth, bid_depth, self._config.max_contracts_per_arb)

        if quantity <= 0:
            return []

        logger.info(
            "%s: micro-arb YES@%d + NO@%d = %d, edge=%d, qty=%d",
            contract_id,
            yes_ask,
            no_ask,
            yes_ask + no_ask,
            arb_edge,
            quantity,
        )

        metadata = {
            "arb_edge_cents": arb_edge,
            "yes_ask": yes_ask,
            "no_ask": no_ask,
            "strategy_type": "microarb",
        }

        return [
            Signal(
                contract_id=contract_id,
                side=Side.YES,
                quantity=quantity,
                price_cents=yes_ask,
                edge_cents=arb_edge,
                model_prob=0.5,
                confidence=1.0,
                strategy=self.name,
                metadata={**metadata, "arb_side": "yes"},
            ),
            Signal(
                contract_id=contract_id,
                side=Side.NO,
                quantity=quantity,
                price_cents=no_ask,
                edge_cents=arb_edge,
                model_prob=0.5,
                confidence=1.0,
                strategy=self.name,
                metadata={**metadata, "arb_side": "no"},
            ),
        ]
