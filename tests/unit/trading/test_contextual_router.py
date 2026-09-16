"""The bandit selects initialized strategy objects, preserving actual fills."""

from unittest.mock import AsyncMock, Mock

import pytest

from sibyl.markets.base import MarketData, Side
from sibyl.trading.contextual_router import ContextualStrategyRouter
from sibyl.trading.contextual_selector import ContextualStrategySelector
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import TradingStrategy


def arm(name):
    child = AsyncMock(spec=TradingStrategy)
    child.name = name
    child.on_market_data.return_value = [Signal("game", Side.YES, 1, 40, 20, 0.6, 0.9, name)]
    child.generate_cycle_signals.return_value = []
    return child


@pytest.mark.anyio
async def test_selected_arm_runs_with_lifecycle_and_signal_context():
    a, b = arm("directional"), arm("mean_reversion")
    selector = ContextualStrategySelector([a.name, b.name])
    selector.select = Mock(return_value=b.name)
    router = ContextualStrategyRouter({a.name: a, b.name: b}, selector)
    await router.on_start()
    signals = await router.on_market_data("game", MarketData("game", 40, 39, 41, 100, 100))
    assert signals[0].strategy == b.name
    assert signals[0].metadata["contextual_arm"] == b.name
    assert selector._contract_strategy == {}  # Unfilled proposals earn no rewards.
    a.on_market_data.assert_not_awaited()
    b.on_market_data.assert_awaited_once()
    await router.on_stop()
    for child in (a, b):
        child.on_start.assert_awaited_once()
        child.on_stop.assert_awaited_once()


@pytest.mark.anyio
async def test_unknown_arm_fails_closed():
    a = arm("directional")
    selector = ContextualStrategySelector([a.name])
    selector.select = Mock(return_value="never_constructed")
    router = ContextualStrategyRouter({a.name: a}, selector)
    assert await router.on_market_data("game", MarketData("game", 40, 39, 41, 100, 100)) == []
    a.on_market_data.assert_not_awaited()


def test_mixed_filled_arms_do_not_receive_combined_contract_reward():
    from types import SimpleNamespace

    selector = ContextualStrategySelector(["a", "b"])
    selector.record_trade_with_context("game", "a", {"vol": 0.2})
    selector.record_trade_with_context("game", "b", {"vol": 0.3})
    before = [(a.alpha, a.beta) for a in selector._arms.values()]
    selector.on_settlement(SimpleNamespace(contract_id="game", realized_pnl_cents=10))
    assert [(a.alpha, a.beta) for a in selector._arms.values()] == before
    assert not selector._contract_strategy


def test_unfilled_measurement_does_not_consume_actual_trade_context():
    from types import SimpleNamespace

    selector = ContextualStrategySelector(["a"])
    selector.record_trade_with_context("game", "a", {"vol": 0.2})
    selector.on_settlement(
        SimpleNamespace(contract_id="game", realized_pnl_cents=0, measurement_only=True)
    )
    assert selector._contract_strategy == {"game": "a"}
