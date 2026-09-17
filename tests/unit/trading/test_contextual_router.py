"""The bandit selects initialized strategy objects, preserving actual fills."""

from dataclasses import replace
from datetime import UTC, datetime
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
    selector.on_settlement(SimpleNamespace(contract_id="game", realized_pnl_cents=10, quantity=1))
    assert [(a.alpha, a.beta) for a in selector._arms.values()] == before
    assert not selector._contract_strategy


def test_unfilled_measurement_does_not_consume_actual_trade_context():
    from sibyl.learning.settlement_bus import SettlementEvent

    selector = ContextualStrategySelector(["a"])
    selector.record_trade_with_context("game", "a", {"vol": 0.2})
    event = SettlementEvent(
        contract_id="game",
        domain="nfl",
        predicted_prob=0.6,
        outcome=True,
        realized_pnl_cents=0,
        quantity=None,
        side="yes",
        settled_at=datetime.now(UTC),
    )
    selector.on_settlement(event)
    assert selector._contract_strategy == {"game": "a"}
    assert selector._arms["a"].beta == 1
    assert selector._linucb_arms["a"].n_updates == 0
    selector.on_settlement(replace(event, quantity=1, realized_pnl_cents=20))
    assert selector._arms["a"].alpha == 2
    assert selector._linucb_arms["a"].n_updates == 1
    assert not selector._contract_strategy


@pytest.mark.anyio
async def test_fill_failure_does_not_starve_real_market_maker():
    from sibyl.trading.market_maker import MarketMaker

    broken = arm("broken")
    broken.on_fill.side_effect = RuntimeError("callback failed")
    mm = MarketMaker()
    selector = ContextualStrategySelector(["broken", mm.name])
    router = ContextualStrategyRouter({"broken": broken, mm.name: mm}, selector)
    await router.on_fill("game", "yes", 40, 10)
    assert mm._inventory["game"] == 10


@pytest.mark.anyio
async def test_start_failure_cleans_all_started_arms_and_preserves_cause():
    a, b, c = arm("a"), arm("b"), arm("c")
    b.on_stop.side_effect = RuntimeError("cleanup failed")
    c.on_start.side_effect = ValueError("startup failed")
    router = ContextualStrategyRouter(
        {"a": a, "b": b, "c": c}, ContextualStrategySelector(["a", "b", "c"])
    )
    with pytest.raises(ValueError, match="startup failed"):
        await router.on_start()
    a.on_stop.assert_awaited_once()
    b.on_stop.assert_awaited_once()


def test_factory_rejects_unscorable_arms_under_enforced_feature_gate():
    from sibyl.cli.factory import _create_contextual_strategy
    from sibyl.config.schema import SibylConfig

    cfg = SibylConfig()
    cfg.strategies.contextual_bandit.enabled = True
    cfg.strategies.contextual_bandit.strategy_names = ["longshot_fader"]
    with pytest.raises(ValueError, match="prediction feature snapshots"):
        _create_contextual_strategy("directional", arm("directional"), cfg, None)
