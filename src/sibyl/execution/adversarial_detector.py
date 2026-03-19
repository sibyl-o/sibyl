"""Adversarial pattern detection for copy trading.

Detects manipulation patterns that sophisticated leaders might use
to exploit copiers:
  - Pump-and-dump: leader enters and rapidly exits at profit
  - Herding velocity: too many leaders entering same market simultaneously
  - Alpha decay: leader's edge eroding over time

Also provides market impact awareness (cap at % of orderbook) and
execution jitter (random delay to avoid detection).

Usage:
    detector = AdversarialDetector()
    pump_score = detector.check_pump_and_dump("0xabc", records)
    herd_score = detector.check_herding_velocity(signals)
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)


@dataclass
class TradeWithExit:
    """A trade paired with its exit for pump-and-dump detection."""

    wallet: str
    token_id: str
    entry_time: datetime
    exit_time: datetime | None = None
    entry_price_cents: int = 50
    exit_price_cents: int | None = None
    side: str = "BUY"


class AdversarialDetector:
    """Detect adversarial leader patterns that could exploit copiers.

    Thresholds:
      - pump_and_dump: reversal rate > 30% flags a leader
      - herding: 5+ leaders in same market within 60s triggers penalty
      - impact: cap order at 20% of visible orderbook liquidity
      - jitter: random 1-5s delay before execution
    """

    def __init__(
        self,
        rapid_exit_hours: float = 2.0,
        pump_threshold: float = 0.30,
        herd_window_seconds: float = 60.0,
        herd_min_leaders: int = 5,
        max_impact_fraction: float = 0.20,
        jitter_min_s: float = 1.0,
        jitter_max_s: float = 5.0,
    ) -> None:
        self._rapid_exit_hours = rapid_exit_hours
        self._pump_threshold = pump_threshold
        self._herd_window_seconds = herd_window_seconds
        self._herd_min_leaders = herd_min_leaders
        self._max_impact_fraction = max_impact_fraction
        self._jitter_min_s = jitter_min_s
        self._jitter_max_s = jitter_max_s
        # Track trade history for pump detection
        self._trade_history: list[TradeWithExit] = []

    def record_entry(
        self,
        wallet: str,
        token_id: str,
        side: str,
        price_cents: int,
        entry_time: datetime | None = None,
    ) -> None:
        """Record a leader trade entry."""
        self._trade_history.append(
            TradeWithExit(
                wallet=wallet,
                token_id=token_id,
                entry_time=entry_time or datetime.now(UTC),
                entry_price_cents=price_cents,
                side=side,
            )
        )

    def record_exit(
        self,
        wallet: str,
        token_id: str,
        price_cents: int,
        exit_time: datetime | None = None,
    ) -> None:
        """Record a leader trade exit. Matches to most recent entry."""
        exit_t = exit_time or datetime.now(UTC)
        for trade in reversed(self._trade_history):
            if trade.wallet == wallet and trade.token_id == token_id and trade.exit_time is None:
                trade.exit_time = exit_t
                trade.exit_price_cents = price_cents
                break

    def check_pump_and_dump(self, wallet: str) -> float:
        """Reversal rate: fraction of trades where leader exits within rapid_exit_hours at profit.

        Returns fraction in [0, 1]. Flag if > pump_threshold (default 30%).
        """
        wallet_trades = [t for t in self._trade_history if t.wallet == wallet]
        if len(wallet_trades) < 5:
            return 0.0  # Insufficient data

        completed = [t for t in wallet_trades if t.exit_time is not None]
        if not completed:
            return 0.0

        rapid_exits_at_profit = 0
        for trade in completed:
            assert trade.exit_time is not None  # guaranteed by filter
            time_held = trade.exit_time - trade.entry_time
            if time_held <= timedelta(hours=self._rapid_exit_hours):
                # Check if exit was at profit
                if trade.exit_price_cents is not None:
                    if trade.side == "BUY" and trade.exit_price_cents > trade.entry_price_cents:
                        rapid_exits_at_profit += 1
                    elif trade.side == "SELL" and trade.exit_price_cents < trade.entry_price_cents:
                        rapid_exits_at_profit += 1

        return rapid_exits_at_profit / len(completed)

    def is_pump_and_dump(self, wallet: str) -> bool:
        """True if leader's pump-and-dump score exceeds threshold."""
        return self.check_pump_and_dump(wallet) > self._pump_threshold

    def check_herding_velocity(
        self,
        signals: list[dict],
    ) -> dict[str, float]:
        """Check if multiple leaders are entering the same market simultaneously.

        Returns {token_id: penalty_factor} where penalty < 1.0 means
        herding detected. Signals should have 'token_id' and 'detected_at' keys.
        """
        # Group signals by token_id
        market_signals: dict[str, list[datetime]] = {}
        for s in signals:
            token_id = s.get("token_id", "")
            if not token_id:
                continue
            detected = s.get("detected_at", "")
            try:
                dt = datetime.fromisoformat(detected)
            except (ValueError, TypeError):
                dt = datetime.now(UTC)
            market_signals.setdefault(token_id, []).append(dt)

        penalties: dict[str, float] = {}
        for token_id, times in market_signals.items():
            if len(times) < self._herd_min_leaders:
                penalties[token_id] = 1.0
                continue

            # Sort and check if min_leaders fall within window
            sorted_times = sorted(times)
            max_in_window = 1
            for i in range(len(sorted_times)):
                count = 1
                for j in range(i + 1, len(sorted_times)):
                    diff = (sorted_times[j] - sorted_times[i]).total_seconds()
                    if diff <= self._herd_window_seconds:
                        count += 1
                    else:
                        break
                max_in_window = max(max_in_window, count)

            if max_in_window >= self._herd_min_leaders:
                # Apply penalty proportional to herding severity
                # 5 leaders = 0.5, 10 leaders = 0.25, etc.
                penalties[token_id] = min(1.0, self._herd_min_leaders / (max_in_window + 1))
                logger.info(
                    "Herding detected: %s has %d leaders in %.0fs window (penalty=%.2f)",
                    token_id[:10],
                    max_in_window,
                    self._herd_window_seconds,
                    penalties[token_id],
                )
            else:
                penalties[token_id] = 1.0

        return penalties

    def cap_for_impact(
        self,
        desired_quantity: int,
        visible_liquidity: int,
    ) -> int:
        """Cap order quantity at max_impact_fraction of visible orderbook liquidity.

        Returns capped quantity.
        """
        if visible_liquidity <= 0:
            return min(desired_quantity, 1)  # Minimum order
        max_qty = int(visible_liquidity * self._max_impact_fraction)
        return max(1, min(desired_quantity, max_qty))

    def get_jitter_seconds(self) -> float:
        """Random delay to add before execution to avoid detection.

        Returns uniform random in [jitter_min_s, jitter_max_s].
        """
        return random.uniform(self._jitter_min_s, self._jitter_max_s)

    def cleanup_old_history(self, days: int = 30) -> int:
        """Remove trade history older than N days. Returns count removed."""
        cutoff = datetime.now(UTC) - timedelta(days=days)
        before = len(self._trade_history)
        self._trade_history = [t for t in self._trade_history if t.entry_time >= cutoff]
        removed = before - len(self._trade_history)
        if removed > 0:
            logger.debug("Cleaned up %d old trade history entries", removed)
        return removed
