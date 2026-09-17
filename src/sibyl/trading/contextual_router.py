"""Execute an explicitly configured roster of contextual-bandit strategies."""

from __future__ import annotations

import logging
from typing import Any

from sibyl.trading.contextual_selector import ContextualStrategySelector
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import TradingStrategy

logger = logging.getLogger(__name__)


class ContextualStrategyRouter(TradingStrategy):
    """Own all arm lifecycles; select one initialized arm per market update.

    This wrapper sits INSIDE domain wrappers, so weather refresh and other
    domain preparation still run before a selected arm produces signals.
    Cycle-driven strategies are intentionally rejected by the factory: selecting
    per-contract arms does not define allocation across portfolio-level cycles.
    """

    def __init__(self, arms: dict[str, TradingStrategy], selector: ContextualStrategySelector):
        super().__init__()
        if not arms or set(arms) != set(selector.strategy_names):
            raise ValueError("contextual arms must exactly match initialized strategies")
        self._arms = dict(arms)
        self.selector = selector
        self.context_provider: Any = None

    @property
    def name(self) -> str:
        return "contextual_router"

    @property
    def strategies(self) -> list[TradingStrategy]:
        return list(self._arms.values())

    async def on_market_data(
        self, contract_id: str, market_data: Any, orderbook: Any = None, positions: Any = None
    ) -> list[Signal]:
        context = self.context_provider(market_data, orderbook) if self.context_provider else {}
        selected = self.selector.select(context=context)
        child = self._arms.get(selected)
        if child is None:
            logger.error("Contextual selector returned unconstructed arm %r", selected)
            return []
        signals = await child.on_market_data(contract_id, market_data, orderbook, positions)
        for signal in signals:
            signal.metadata["contextual_arm"] = selected
            signal.metadata["contextual_context"] = dict(context)
        return signals

    async def on_start(self) -> None:
        started = []
        try:
            for child in self.strategies:
                await child.on_start()
                started.append(child)
        except BaseException:
            for child in reversed(started):
                try:
                    await child.on_stop()
                except BaseException:
                    logger.exception("Contextual startup rollback failed for %s", child.name)
            raise
        await super().on_start()

    async def on_stop(self) -> None:
        try:
            for child in reversed(self.strategies):
                try:
                    await child.on_stop()
                except Exception:
                    logger.exception("Failed to stop contextual arm %s", child.name)
        finally:
            await super().on_stop()

    async def on_cycle_start(self, positions: Any = None) -> None:
        for child in self.strategies:
            await child.on_cycle_start(positions)

    async def on_fill(self, contract_id: str, side: str, price_cents: int, quantity: int) -> None:
        # Arms share a position book, like SignalEnsembleStrategy; every arm
        # observes actual inventory. Reward attribution uses the signal's arm.
        for child in self.strategies:
            try:
                await child.on_fill(contract_id, side, price_cents, quantity)
            except Exception:
                logger.exception("Contextual fill callback failed for %s", child.name)

    def update_bankroll(self, equity_cents: int) -> None:
        for child in self.strategies:
            child.update_bankroll(equity_cents)

    def set_shadow_forecaster(self, forecaster: Any) -> None:
        for child in self.strategies:
            hook = getattr(child, "set_shadow_forecaster", None)
            if hook is not None:
                try:
                    hook(forecaster)
                except Exception:
                    logger.exception("Contextual shadow forward failed for %s", child.name)
