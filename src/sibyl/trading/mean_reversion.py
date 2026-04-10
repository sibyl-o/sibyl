"""Bollinger-band mean-reversion strategy for prediction markets.

Tracks per-contract YES-price histories in ring buffers, computes a
Bollinger-band Z-score, and generates entry/exit signals when price
deviates significantly from the rolling mean.

Core logic:
    z = (current_price - mean) / std_dev
    z > +entry_z  → price above upper band → SELL YES (expect reversion down)
    z < -entry_z  → price below lower band → BUY YES  (expect reversion up)
    |z| < exit_z  → mean-reversion complete → exit existing position

Filters:
    - Velocity (rate-of-change deceleration) — only enter when momentum fading
    - Time decay — scale size inversely with days-to-expiry
    - Cold start — require min_observations before trading

Sizing: Simplified Kelly fraction scaled by |z| and time-decay.

Usage:
    from sibyl.trading.mean_reversion import MeanReversionStrategy, MeanReversionConfig

    strategy = MeanReversionStrategy(
        config=MeanReversionConfig(entry_z_threshold=2.0),
    )
    signals = await strategy.on_market_data(contract_id, market_data, orderbook, positions)
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)


@dataclass
class MeanReversionConfig(StrategyConfig):
    """Configuration for the Bollinger-band mean-reversion strategy."""

    # Bollinger band thresholds
    entry_z_threshold: float = 2.0  # |z| must exceed this to enter
    exit_z_threshold: float = 0.5  # |z| must fall below this to exit

    # IBS confirmation filter (Item 6.1: IBS<0.3 AND price<lower band)
    # When enabled, BUY entries require IBS < ibs_threshold (oversold bar).
    # SPY: 75% win rate, PF 2.02. QQQ: 70.74% win, PF 2.15.
    use_ibs_filter: bool = False
    ibs_threshold: float = 0.3

    # Ring buffer
    lookback_window: int = 50  # Max price observations per contract

    # Velocity filter
    velocity_lookback: int = 5  # Periods for rate-of-change calculation

    # Cold start
    min_observations: int = 20  # Minimum data points before trading

    # Time decay
    min_days_to_expiry: float = 1.0  # Skip trade if fewer days remain

    # Sizing
    reversion_confidence: float = 0.6  # Base confidence for mean-reversion trades
    kelly_fraction_cap: float = 0.10  # Maximum Kelly fraction
    bankroll_cents: int = 100_000  # Default bankroll ($1,000)
    max_contracts_per_signal: int = 50  # Cap per signal

    # Cooldown
    cooldown_seconds: int = 120  # 2 min between signals on same contract

    # 13.2: Intraday stop-loss
    intraday_stop_multiplier: float = 0.0  # 0 = disabled, typical: 3.0


class MeanReversionStrategy(TradingStrategy):
    """Bollinger-band Z-score mean-reversion strategy.

    Maintains per-contract price history ring buffers and generates
    entry/exit signals based on Z-score deviations from the rolling mean.
    A velocity filter ensures we only enter when price momentum is fading.

    An optional shared ``price_tracker`` can be provided so that price
    observations are **also** recorded in the shared
    ``PriceHistoryTracker`` (used by VPIN, streaming, and other
    components).  The internal deque is always kept as the primary
    computation source; the tracker is purely an additional recording
    destination.
    """

    def __init__(
        self,
        config: MeanReversionConfig | None = None,
        price_tracker: Any | None = None,
    ) -> None:
        cfg = config or MeanReversionConfig()
        super().__init__(cfg)
        self._config: MeanReversionConfig = cfg
        # Per-contract price history ring buffers
        self._price_history: dict[str, deque[int]] = {}
        # Optional shared tracker (PriceHistoryTracker instance)
        self._price_tracker = price_tracker
        self._stats = {
            "signals_generated": 0,
            "entries_buy_yes": 0,
            "entries_sell_yes": 0,
            "exits_generated": 0,
            "skipped_cold_start": 0,
            "skipped_velocity": 0,
            "skipped_time_decay": 0,
            "skipped_zero_std": 0,
            "skipped_intraday_stop": 0,
        }

    @property
    def name(self) -> str:
        return "mean_reversion"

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
        """Generate mean-reversion signals from market data updates."""
        # Get YES price
        yes_price = self._get_yes_price(market_data, orderbook)
        if yes_price is None:
            return []

        # Update ring buffer
        self._record_price(contract_id, yes_price)

        history = self._price_history[contract_id]

        # Cold-start protection
        if len(history) < self._config.min_observations:
            self._stats["skipped_cold_start"] += 1
            return []

        # Compute Bollinger-band Z-score
        z_score = self._compute_z_score(history, yes_price)
        mean_price = self._mean(history)

        # 13.2: Intraday stop-loss — exit if |z| exceeds stop multiplier
        if self._config.intraday_stop_multiplier > 0 and z_score is not None and positions:
            stop_signal = self._check_intraday_stop(
                contract_id,
                z_score,
                yes_price,
                mean_price,
                positions,
            )
            if stop_signal is not None:
                return [stop_signal]

        # Check for exit signal first (when position exists).
        # Zero std (z_score=None) means price is stable → treat as z=0 for exits.
        exit_z = z_score if z_score is not None else 0.0
        exit_signal = self._check_exit(
            contract_id,
            exit_z,
            yes_price,
            mean_price,
            positions,
        )
        if exit_signal is not None:
            return [exit_signal]

        # No entry signals if z-score is undefined (zero std dev)
        if z_score is None:
            self._stats["skipped_zero_std"] += 1
            return []

        # Cooldown check (only for entry signals)
        if not self._check_cooldown(contract_id):
            return []

        # Skip entry if already holding a position on this contract
        if positions:
            for pos in positions:
                if pos.contract_id == contract_id and pos.quantity > 0:
                    self._stats["skipped_existing_position"] = (
                        self._stats.get("skipped_existing_position", 0) + 1
                    )
                    return []

        # Check entry conditions
        if abs(z_score) <= self._config.entry_z_threshold:
            return []

        # IBS confirmation filter (Item 6.1): require oversold bar for buys
        if self._config.use_ibs_filter and z_score < -self._config.entry_z_threshold:
            ibs = self._compute_ibs(market_data)
            if ibs is not None and ibs >= self._config.ibs_threshold:
                self._stats["skipped_ibs"] = self._stats.get("skipped_ibs", 0) + 1
                return []

        # Velocity filter — price must be decelerating
        if not self._check_velocity(history, z_score):
            self._stats["skipped_velocity"] += 1
            return []

        # Time decay
        time_decay_factor = self._compute_time_decay(market_data)
        if time_decay_factor <= 0.0:
            self._stats["skipped_time_decay"] += 1
            return []

        # Determine side
        if z_score < -self._config.entry_z_threshold:
            # Price below lower band → BUY YES (expect reversion up)
            side = Side.YES
            price_cents = yes_price
        else:
            # Price above upper band → SELL YES (buy NO, expect reversion down)
            side = Side.NO
            price_cents = 100 - yes_price

        # Edge = distance from mean (in cents)
        edge_cents = abs(yes_price - round(mean_price))
        if edge_cents < self._config.min_edge_cents:
            return []

        # Sizing
        quantity = self._compute_quantity(
            z_score,
            time_decay_factor,
            price_cents,
        )
        if quantity <= 0:
            return []

        # Model prob = mean price / 100 (the expected reversion target)
        model_prob = mean_price / 100.0

        signal = Signal(
            contract_id=contract_id,
            side=side,
            quantity=quantity,
            price_cents=max(1, min(99, price_cents)),
            edge_cents=edge_cents,
            model_prob=model_prob,
            confidence=self._config.reversion_confidence,
            strategy=self.name,
            kelly_fraction=min(
                abs(z_score) * self._config.reversion_confidence / 100.0,
                self._config.kelly_fraction_cap,
            ),
            metadata={
                "z_score": round(z_score, 4),
                "mean_price": round(mean_price, 2),
                "std_dev": round(self._std(history), 4),
                "yes_price_cents": yes_price,
                "time_decay_factor": round(time_decay_factor, 4),
                "observations": len(history),
            },
        )

        self._record_signal(contract_id)
        self._stats["signals_generated"] += 1
        if side == Side.YES:
            self._stats["entries_buy_yes"] += 1
        else:
            self._stats["entries_sell_yes"] += 1

        logger.info(
            "MEAN_REV: %s %s %dx @%d¢ z=%.2f edge=%d¢ decay=%.2f",
            side.value.upper(),
            contract_id,
            quantity,
            price_cents,
            z_score,
            edge_cents,
            time_decay_factor,
        )

        return [signal]

    # ------------------------------------------------------------------
    # Price history
    # ------------------------------------------------------------------

    def _record_price(self, contract_id: str, price: int) -> None:
        """Append a price observation to the contract's ring buffer.

        Also records into the shared PriceHistoryTracker (if provided) so
        that other components (VPIN, streaming) can consume the data.
        """
        if contract_id not in self._price_history:
            self._price_history[contract_id] = deque(
                maxlen=self._config.lookback_window,
            )
        self._price_history[contract_id].append(price)
        if self._price_tracker is not None:
            self._price_tracker.record(contract_id, price)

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

    # ------------------------------------------------------------------
    # Bollinger band Z-score
    # ------------------------------------------------------------------

    @staticmethod
    def _mean(history: deque[int]) -> float:
        """Compute mean of the price history."""
        return sum(history) / len(history)

    @staticmethod
    def _std(history: deque[int]) -> float:
        """Compute sample standard deviation of the price history (ddof=1)."""
        n = len(history)
        if n < 2:
            return 0.0
        mean = sum(history) / n
        variance = sum((x - mean) ** 2 for x in history) / (n - 1)
        return math.sqrt(variance)

    def _compute_z_score(
        self,
        history: deque[int],
        current_price: int,
    ) -> float | None:
        """Compute Bollinger-band Z-score. Returns None if std ~= 0."""
        std = self._std(history)
        if std < 1e-9:
            return None
        mean = self._mean(history)
        return (current_price - mean) / std

    # ------------------------------------------------------------------
    # Velocity filter
    # ------------------------------------------------------------------

    def _check_velocity(self, history: deque[int], z_score: float) -> bool:
        """Verify price is decelerating (momentum fading).

        velocity = latest - price_n_ago
        acceleration = current_velocity - previous_velocity

        For BUY YES (z < -entry): require acceleration > 0 (downward decelerating)
        For SELL YES (z > +entry): require acceleration < 0 (upward decelerating)
        """
        lookback = self._config.velocity_lookback
        # Need at least lookback + 1 prices for two velocity readings
        if len(history) < lookback + 1:
            return True  # Not enough data → pass filter

        prices = list(history)

        # Current velocity: latest vs lookback periods ago
        current_velocity = prices[-1] - prices[-1 - lookback]

        # Previous velocity: one step earlier
        prev_velocity = prices[-2] - prices[-2 - lookback]

        acceleration = current_velocity - prev_velocity

        if z_score < -self._config.entry_z_threshold:
            # Buying YES — price below band, need deceleration (acceleration > 0)
            return acceleration > 0
        else:
            # Selling YES — price above band, need deceleration (acceleration < 0)
            return acceleration < 0

    # ------------------------------------------------------------------
    # IBS filter (Item 6.1)
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_ibs(market_data: MarketData) -> float | None:
        """Internal Bar Strength = (close - low) / (high - low).

        Returns value in [0, 1] or None if high/low unavailable.
        IBS < 0.3 indicates oversold bar (Elite Trader #2, r/algotrading #5).
        """
        hi = getattr(market_data, "high_cents", None)
        lo = getattr(market_data, "low_cents", None)
        cl = getattr(market_data, "last_price_cents", None)
        if hi is None or lo is None or cl is None:
            return None
        bar_range = hi - lo
        if bar_range <= 0:
            return 0.5
        return float((cl - lo) / bar_range)

    # ------------------------------------------------------------------
    # Time decay
    # ------------------------------------------------------------------

    def _compute_time_decay(self, market_data: MarketData) -> float:
        """Compute time-decay scaling factor from days-to-expiry.

        Returns 0.0 if too close to expiry (skip trade).
        Returns 1.0 if no expiration info or far enough from expiry.
        """
        expiration = market_data.expiration
        if expiration is None:
            return 1.0

        now = datetime.now(UTC)
        days_to_expiry = (expiration - now).total_seconds() / 86400.0

        if days_to_expiry < self._config.min_days_to_expiry:
            return 0.0

        # Linear ramp from 0 at min_days to 1 at 30 days
        max_decay_days = getattr(self._config, "max_decay_days", 30.0)
        range_days = max(1e-6, max_decay_days - self._config.min_days_to_expiry)
        return min(1.0, (days_to_expiry - self._config.min_days_to_expiry) / range_days)

    # ------------------------------------------------------------------
    # Exit signals
    # ------------------------------------------------------------------

    def _check_exit(
        self,
        contract_id: str,
        z_score: float,
        yes_price: int,
        mean_price: float,
        positions: list[Position] | None,
    ) -> Signal | None:
        """Generate exit signal when z-score reverts toward mean."""
        if not positions:
            return None

        # Find our position on this contract
        position = None
        for pos in positions:
            if pos.contract_id == contract_id:
                position = pos
                break

        if position is None or position.quantity <= 0:
            return None

        # Only exit when |z| < exit threshold (mean reversion complete)
        if abs(z_score) >= self._config.exit_z_threshold:
            return None

        # Exit: sell what we bought, buy back what we sold
        # If we have YES position → exit by selling YES (side=NO is "sell YES")
        # If we have NO position → exit by buying YES (side=YES)
        if position.side == Side.YES:
            exit_side = Side.NO
            price_cents = 100 - yes_price
        else:
            exit_side = Side.YES
            price_cents = yes_price

        edge_cents = abs(yes_price - round(mean_price))

        signal = Signal(
            contract_id=contract_id,
            side=exit_side,
            quantity=position.quantity,
            price_cents=max(1, min(99, price_cents)),
            edge_cents=max(edge_cents, 1),  # Min 1¢ edge on exits to pass zero-edge filter
            model_prob=mean_price / 100.0,
            confidence=self._config.reversion_confidence,
            strategy=self.name,
            metadata={
                "z_score": round(z_score, 4),
                "exit": True,
                "position_side": position.side.value,
                "position_qty": position.quantity,
            },
        )

        self._stats["exits_generated"] += 1
        self._stats["signals_generated"] += 1

        logger.info(
            "MEAN_REV EXIT: %s %s %dx @%d¢ z=%.2f",
            exit_side.value.upper(),
            contract_id,
            position.quantity,
            price_cents,
            z_score,
        )

        return signal

    # ------------------------------------------------------------------
    # Intraday stop-loss (Cat 13.2)
    # ------------------------------------------------------------------

    def _check_intraday_stop(
        self,
        contract_id: str,
        z_score: float,
        yes_price: int,
        mean_price: float,
        positions: list[Position] | None,
    ) -> Signal | None:
        """Emergency exit if |z-score| exceeds intraday stop multiplier."""
        if not positions:
            return None

        position = None
        for pos in positions:
            if pos.contract_id == contract_id:
                position = pos
                break

        if position is None or position.quantity <= 0:
            return None

        if abs(z_score) < self._config.intraday_stop_multiplier:
            return None

        # Emergency exit
        if position.side == Side.YES:
            exit_side = Side.NO
            price_cents = 100 - yes_price
        else:
            exit_side = Side.YES
            price_cents = yes_price

        edge_cents = abs(yes_price - round(mean_price))

        signal = Signal(
            contract_id=contract_id,
            side=exit_side,
            quantity=position.quantity,
            price_cents=max(1, min(99, price_cents)),
            edge_cents=max(edge_cents, 1),
            model_prob=mean_price / 100.0,
            confidence=self._config.reversion_confidence,
            strategy=self.name,
            metadata={
                "z_score": round(z_score, 4),
                "intraday_stop": True,
                "stop_multiplier": self._config.intraday_stop_multiplier,
                "position_side": position.side.value,
                "position_qty": position.quantity,
            },
        )

        self._stats["skipped_intraday_stop"] += 1
        self._stats["exits_generated"] += 1
        self._stats["signals_generated"] += 1

        logger.info(
            "MEAN_REV INTRADAY STOP: %s %s %dx @%d¢ z=%.2f (stop=%.1f)",
            exit_side.value.upper(),
            contract_id,
            position.quantity,
            price_cents,
            z_score,
            self._config.intraday_stop_multiplier,
        )

        return signal

    # ------------------------------------------------------------------
    # Sizing
    # ------------------------------------------------------------------

    def _compute_quantity(
        self,
        z_score: float,
        time_decay_factor: float,
        cost_per_contract: int,
    ) -> int:
        """Compute position size using simplified Kelly with time decay.

        kelly = |z_score| * reversion_confidence / 100
        quantity = bankroll * kelly * time_decay_factor / cost_per_contract
        """
        if cost_per_contract <= 0:
            return 0

        kelly = abs(z_score) * self._config.reversion_confidence / 100.0
        kelly = min(kelly, self._config.kelly_fraction_cap)

        quantity = int(self._config.bankroll_cents * kelly * time_decay_factor / cost_per_contract)
        return min(max(quantity, 0), self._config.max_contracts_per_signal)
