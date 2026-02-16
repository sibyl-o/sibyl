"""
Statistical arbitrage strategy for correlated prediction market contracts.

Identifies contracts with structural relationships (e.g., "Chiefs win AFC"
implies possible "Chiefs win Super Bowl") and trades when their prices
diverge beyond expected bounds.

Core concept:
    If P(A) must be >= P(B) by logical necessity (B implies A occurred),
    then when contract_A trades below contract_B, the spread is mispriced.
    Buy A, sell B, and wait for mean reversion.

Example:
    "KC wins AFC" at 40c, "KC wins Super Bowl" at 45c
    → Super Bowl win requires AFC win, so AFC should be >= Super Bowl
    → Buy AFC@40, sell Super Bowl@45 → 5c expected convergence

Usage:
    from sibyl.trading.stat_arb import StatArbStrategy, StatArbConfig

    strategy = StatArbStrategy(config=StatArbConfig(z_score_threshold=2.0))
    strategy.add_pair("KXNFL-26-AFC-KC", "KXNFL-26-SB-KC", relationship="implies")
    signals = await strategy.on_market_data(contract_id, market_data)
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)


@dataclass
class StatArbConfig(StrategyConfig):
    """Configuration for statistical arbitrage."""

    z_score_threshold: float = 2.0  # Standard deviations from mean spread to trigger
    lookback_window: int = 100  # Number of spread observations for mean/std calculation
    min_observations: int = 20  # Minimum observations before trading
    max_contracts_per_signal: int = 50
    cooldown_seconds: int = 30
    min_edge_cents: int = 2  # Minimum spread divergence in cents


@dataclass
class ContractPairDef:
    """Definition of a correlated contract pair for stat arb."""

    contract_a: str  # "Parent" contract (e.g., "wins AFC")
    contract_b: str  # "Child" contract (e.g., "wins Super Bowl")
    relationship: str = "implies"  # "implies" (A >= B), "inverse", "correlated"
    expected_spread_cents: float = 0.0  # Historical mean spread (A - B)


@dataclass
class PairState:
    """Runtime state for a tracked pair."""

    definition: ContractPairDef
    price_a: int | None = None
    price_b: int | None = None
    spread_history: deque = field(default_factory=lambda: deque(maxlen=100))
    last_signal_at: datetime | None = None

    @property
    def current_spread(self) -> int | None:
        """Current spread: price_a - price_b in cents."""
        if self.price_a is not None and self.price_b is not None:
            return self.price_a - self.price_b
        return None

    @property
    def mean_spread(self) -> float | None:
        """Mean of historical spread observations."""
        if len(self.spread_history) < 2:
            return None
        return float(sum(self.spread_history)) / len(self.spread_history)

    @property
    def std_spread(self) -> float | None:
        """Standard deviation of historical spread."""
        if len(self.spread_history) < 2:
            return None
        mean = self.mean_spread
        variance = sum((x - mean) ** 2 for x in self.spread_history) / (
            len(self.spread_history) - 1
        )
        return math.sqrt(variance) if variance > 0 else None

    @property
    def z_score(self) -> float | None:
        """Z-score of current spread vs historical distribution."""
        spread = self.current_spread
        mean = self.mean_spread
        std = self.std_spread
        if spread is not None and mean is not None and std is not None and std > 0:
            return (spread - mean) / std
        return None


class StatArbStrategy(TradingStrategy):
    """Statistical arbitrage on correlated contract pairs.

    Monitors price spreads between logically related contracts and
    generates signals when the spread diverges beyond z_score_threshold
    standard deviations from its historical mean.

    Pairs must be registered via add_pair() before they can be traded.
    The strategy builds a spread history from incoming market data and
    starts generating signals after min_observations are collected.
    """

    def __init__(self, config: StatArbConfig | None = None):
        cfg = config or StatArbConfig()
        super().__init__(cfg)
        self._config: StatArbConfig = cfg

        # Pair tracking
        self._pairs: dict[str, PairState] = {}  # pair_key -> state
        self._contract_to_pairs: dict[str, list[str]] = {}  # contract_id -> [pair_keys]

        self._stats = {
            "signals_generated": 0,
            "pairs_tracked": 0,
            "convergence_trades": 0,
        }

    @property
    def name(self) -> str:
        return "stat_arb"

    @property
    def stats(self) -> dict:
        return {**self._stats}

    def add_pair(
        self,
        contract_a: str,
        contract_b: str,
        relationship: str = "implies",
    ) -> str:
        """Register a correlated pair for monitoring.

        Returns the pair key for reference.
        """
        pair_def = ContractPairDef(
            contract_a=contract_a,
            contract_b=contract_b,
            relationship=relationship,
        )
        pair_key = f"{contract_a}|{contract_b}"
        self._pairs[pair_key] = PairState(
            definition=pair_def,
            spread_history=deque(maxlen=self._config.lookback_window),
        )

        # Map contracts to pairs for fast lookup
        self._contract_to_pairs.setdefault(contract_a, []).append(pair_key)
        self._contract_to_pairs.setdefault(contract_b, []).append(pair_key)

        self._stats["pairs_tracked"] = len(self._pairs)
        logger.info("StatArb: tracking pair %s (%s)", pair_key, relationship)
        return pair_key

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Update price tracking and check for stat arb signals."""
        pair_keys = self._contract_to_pairs.get(contract_id, [])
        if not pair_keys:
            return []

        # Get current price
        price_cents = self._extract_price(market_data, orderbook)
        if price_cents is None:
            return []

        signals: list[Signal] = []

        for pair_key in pair_keys:
            pair = self._pairs[pair_key]

            # Update the correct side
            if contract_id == pair.definition.contract_a:
                pair.price_a = price_cents
            elif contract_id == pair.definition.contract_b:
                pair.price_b = price_cents

            # Record spread observation
            spread = pair.current_spread
            if spread is not None:
                pair.spread_history.append(spread)

            # Check for signal
            pair_signals = self._check_pair(pair)
            signals.extend(pair_signals)

        return signals

    def _check_pair(self, pair: PairState) -> list[Signal]:
        """Check a pair for stat arb opportunity."""
        if len(pair.spread_history) < self._config.min_observations:
            return []

        z = pair.z_score
        if z is None:
            return []

        spread = pair.current_spread
        if spread is None:
            return []

        # Z-score beyond threshold → spread has diverged
        if abs(z) < self._config.z_score_threshold:
            return []

        if abs(spread) < self._config.min_edge_cents:
            return []

        signals = []

        if z < -self._config.z_score_threshold:
            # Spread is abnormally negative (A is cheap relative to B)
            # Buy A (expect it to rise relative to B)
            # Sell B (expect it to fall relative to A)
            if pair.price_a is not None and 1 <= pair.price_a <= 99:
                signals.append(Signal(
                    contract_id=pair.definition.contract_a,
                    side=Side.YES,
                    quantity=self._config.max_contracts_per_signal,
                    price_cents=pair.price_a,
                    edge_cents=abs(spread),
                    model_prob=0.5,  # No directional view, just spread
                    confidence=min(1.0, abs(z) / 4.0),
                    strategy=self.name,
                ))
            if pair.price_b is not None and 1 <= pair.price_b <= 99:
                signals.append(Signal(
                    contract_id=pair.definition.contract_b,
                    side=Side.NO,
                    quantity=self._config.max_contracts_per_signal,
                    price_cents=100 - pair.price_b,
                    edge_cents=abs(spread),
                    model_prob=0.5,
                    confidence=min(1.0, abs(z) / 4.0),
                    strategy=self.name,
                ))

        elif z > self._config.z_score_threshold:
            # Spread is abnormally positive (A is expensive relative to B)
            # Sell A, Buy B
            if pair.price_a is not None and 1 <= pair.price_a <= 99:
                signals.append(Signal(
                    contract_id=pair.definition.contract_a,
                    side=Side.NO,
                    quantity=self._config.max_contracts_per_signal,
                    price_cents=100 - pair.price_a,
                    edge_cents=abs(spread),
                    model_prob=0.5,
                    confidence=min(1.0, abs(z) / 4.0),
                    strategy=self.name,
                ))
            if pair.price_b is not None and 1 <= pair.price_b <= 99:
                signals.append(Signal(
                    contract_id=pair.definition.contract_b,
                    side=Side.YES,
                    quantity=self._config.max_contracts_per_signal,
                    price_cents=pair.price_b,
                    edge_cents=abs(spread),
                    model_prob=0.5,
                    confidence=min(1.0, abs(z) / 4.0),
                    strategy=self.name,
                ))

        if signals:
            self._stats["signals_generated"] += len(signals)
            self._stats["convergence_trades"] += 1
            logger.info(
                "STAT_ARB %s|%s: spread=%d z=%.2f signals=%d",
                pair.definition.contract_a,
                pair.definition.contract_b,
                spread,
                z,
                len(signals),
            )

        return signals

    def _extract_price(
        self, market_data: MarketData, orderbook: OrderBook | None
    ) -> int | None:
        """Extract best price from market data."""
        if orderbook is not None and orderbook.mid_price_cents is not None:
            return int(orderbook.mid_price_cents)
        if market_data.last_price_cents and 1 <= market_data.last_price_cents <= 99:
            return market_data.last_price_cents
        return None
