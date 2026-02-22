"""Dual-exchange executor — routes signals to Kalshi or Polymarket executors.

Thin wrapper holding two TradeExecutor instances, dispatching each signal
to the correct exchange based on ``signal.metadata["target_exchange"]``.
Signals without a ``target_exchange`` key default to Kalshi.

This class does NOT replace TradeExecutor — it composes two of them.
Single-exchange code is completely untouched.

Usage:
    dual = DualExchangeExecutor(kalshi_executor, polymarket_executor)
    orders = await dual.submit_signals(arb_signals)
    await dual.sweep_stale_orders()
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from sibyl.execution.trade_executor import TradeExecutor
from sibyl.markets.base import Order
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


class DualExchangeExecutor:
    """Routes signals to the correct exchange executor.

    Attributes:
        kalshi: TradeExecutor wired to Kalshi.
        polymarket: TradeExecutor wired to Polymarket.
    """

    def __init__(
        self,
        kalshi: TradeExecutor,
        polymarket: TradeExecutor,
    ) -> None:
        self.kalshi = kalshi
        self.polymarket = polymarket

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------

    def _route(self, signal: Signal) -> TradeExecutor:
        """Pick the executor based on signal metadata."""
        exchange = signal.metadata.get("target_exchange", "kalshi")
        if exchange == "polymarket":
            return self.polymarket
        return self.kalshi

    # ------------------------------------------------------------------
    # Signal submission
    # ------------------------------------------------------------------

    async def submit_signal(self, signal: Signal) -> Order:
        """Submit a single signal to the correct exchange."""
        executor = self._route(signal)
        return await executor.submit_signal(signal)

    async def submit_signals(self, signals: list[Signal]) -> list[Order]:
        """Submit multiple signals, routing each to the correct exchange."""
        if not signals:
            return []

        kalshi_signals: list[Signal] = []
        poly_signals: list[Signal] = []

        for sig in signals:
            if sig.metadata.get("target_exchange") == "polymarket":
                poly_signals.append(sig)
            else:
                kalshi_signals.append(sig)

        tasks: list[asyncio.Task] = []
        if kalshi_signals:
            tasks.append(self.kalshi.submit_signals(kalshi_signals))
        if poly_signals:
            tasks.append(self.polymarket.submit_signals(poly_signals))

        if not tasks:
            return []

        gathered = await asyncio.gather(*tasks)
        results: list[Order] = []
        for r in gathered:
            results.extend(r)
        return results

    # ------------------------------------------------------------------
    # Order management
    # ------------------------------------------------------------------

    async def cancel_all(self, contract_id: str | None = None) -> int:
        """Cancel orders on BOTH exchanges concurrently, return total count."""
        k, p = await asyncio.gather(
            self.kalshi.cancel_all(contract_id),
            self.polymarket.cancel_all(contract_id),
        )
        return k + p

    async def sweep_stale_orders(self) -> list[Order]:
        """Sweep stale maker orders on both exchanges concurrently."""
        k_replacements, p_replacements = await asyncio.gather(
            self.kalshi.sweep_stale_orders(),
            self.polymarket.sweep_stale_orders(),
        )
        return k_replacements + p_replacements

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    def set_on_fill(self, callback: Callable[[Order, Signal], None]) -> None:
        """Wire the same fill callback to both inner executors."""
        self.kalshi.on_fill = callback
        self.polymarket.on_fill = callback

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    @property
    def stats(self) -> dict[str, Any]:
        """Merged stats from both executors."""
        k = self.kalshi.stats
        p = self.polymarket.stats
        return {
            "kalshi": k,
            "polymarket": p,
            "submitted": k["submitted"] + p["submitted"],
            "filled": k["filled"] + p["filled"],
            "rejected": k["rejected"] + p["rejected"],
            "active_orders": k["active_orders"] + p["active_orders"],
        }
