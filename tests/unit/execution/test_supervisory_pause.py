"""A domain pause must cover submissions and retries without clearing risk halts."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from sibyl.execution.trade_executor import ExecutorConfig, TradeExecutor
from sibyl.markets.base import MarketClient, OrderStatus, RateLimitError, Side
from sibyl.trading.signal import Signal


def signal(domain="nfl"):
    return Signal(
        contract_id=f"{domain}-contract",
        side=Side.YES,
        quantity=1,
        price_cents=50,
        edge_cents=10,
        model_prob=0.6,
        confidence=0.9,
        strategy="test",
        domain=domain,
    )


def client():
    venue = AsyncMock(spec=MarketClient)

    async def fill(order):
        order.status = OrderStatus.FILLED
        return order

    venue.place_order.side_effect = fill
    return venue


@pytest.mark.anyio
async def test_submission_guard_is_domain_scoped():
    venue = client()
    executor = TradeExecutor(venue, ExecutorConfig(max_retries=0, use_batch_api=False))
    executor.submission_guard = lambda sig: sig.domain != "nfl"
    orders = await executor.submit_signals([signal("nfl"), signal("mlb")])
    assert [order.contract_id for order in orders] == ["mlb-contract"]
    assert [call.args[0].contract_id for call in venue.place_order.call_args_list] == [
        "mlb-contract"
    ]


@pytest.mark.anyio
async def test_pause_during_retry_prevents_another_order_attempt():
    venue = client()
    executor = TradeExecutor(venue, ExecutorConfig(max_retries=1, use_batch_api=False))
    allowed = True
    executor.submission_guard = lambda sig: allowed

    async def pause_then_limit(order):
        nonlocal allowed
        allowed = False
        raise RateLimitError("retry after pause")

    venue.place_order.side_effect = pause_then_limit
    order = await executor.submit_signal(signal())
    assert venue.place_order.call_count == 1
    assert order.status == OrderStatus.REJECTED


@pytest.mark.anyio
async def test_batch_retry_removes_only_the_newly_paused_domain():
    venue = client()
    executor = TradeExecutor(venue, ExecutorConfig(max_retries=1, use_batch_api=True))
    paused = set()
    executor.submission_guard = lambda sig: sig.domain not in paused
    sent = []

    async def pause_then_fill(orders):
        sent.append([order.contract_id for order in orders])
        if len(sent) == 1:
            paused.add("nfl")
            raise RateLimitError("retry after domain pause")
        for order in orders:
            order.status = OrderStatus.FILLED
        return orders

    venue.batch_place_orders.side_effect = pause_then_fill
    orders = await executor.submit_signals([signal("nfl"), signal("mlb")])
    assert sent == [["nfl-contract", "mlb-contract"], ["mlb-contract"]]
    assert {order.contract_id: order.status for order in orders} == {
        "nfl-contract": OrderStatus.REJECTED,
        "mlb-contract": OrderStatus.FILLED,
    }


@pytest.mark.anyio
async def test_guard_failure_cannot_place_order():
    venue = client()
    executor = TradeExecutor(venue)

    def broken(sig):
        raise OSError("unreadable control")

    executor.submission_guard = broken
    assert await executor.submit_signal(signal()) is None
    venue.place_order.assert_not_called()


@pytest.mark.anyio
async def test_paused_stale_order_is_cancelled_without_requote():
    venue = client()
    executor = TradeExecutor(venue, ExecutorConfig(max_retries=0))

    async def resting(order):
        order.status = OrderStatus.OPEN
        return order

    venue.place_order.side_effect = resting
    order = await executor.submit_signal(signal())
    tracked = executor.get_tracked_order(order.order_id)
    tracked.max_age_seconds = 1
    tracked.max_requotes = 2
    tracked.submitted_at = datetime.now(UTC) - timedelta(seconds=10)

    async def cancel(order_id):
        order.status = OrderStatus.CANCELLED
        return order

    venue.cancel_order.side_effect = cancel
    executor.submission_guard = lambda sig: False
    assert await executor.sweep_stale_orders() == []
    assert order.status == OrderStatus.CANCELLED
    assert venue.place_order.call_count == 1


def build_trader(venue):
    from unittest.mock import MagicMock

    from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
    from sibyl.monitoring.pnl_tracker import PnLTracker
    from sibyl.risk.kill_switch import KillSwitch
    from sibyl.risk.risk_manager import RiskManager
    from sibyl.trading.strategy import TradingStrategy

    risk = MagicMock(spec=RiskManager)
    risk.kill_switch = KillSwitch(initial_equity_cents=100_000, domain="nfl")
    return LiveTrader(
        config=LiveTraderConfig(contract_ids=["KXNFLGAME-26SEP20BUFNE-BUF"]),
        client=venue,
        strategy=AsyncMock(spec=TradingStrategy),
        risk_manager=risk,
        executor=TradeExecutor(venue, ExecutorConfig(max_retries=0)),
        pnl_tracker=PnLTracker(initial_equity_cents=100_000),
    )


@pytest.mark.anyio
async def test_action_to_real_trader_pause_resume_preserves_risk_latch(tmp_path, monkeypatch):
    from sibyl.architect.actions import ActionCatalog

    monkeypatch.chdir(tmp_path)
    venue = client()
    trader = build_trader(venue)
    actions = ActionCatalog(dry_run=False)
    trader._risk_manager.kill_switch.trigger("drawdown")
    assert actions.execute({"type": "pause", "domain": "nfl"})
    assert await trader._executor.submit_signal(signal()) is None
    assert actions.execute({"type": "resume", "domain": "nfl"})
    assert trader._risk_manager.kill_switch.is_triggered
    assert trader._supervisor_allows_signal(signal())


@pytest.mark.anyio
async def test_pause_ack_does_not_claim_failed_cancel_succeeded(tmp_path, monkeypatch):
    import json

    from sibyl.architect.actions import ActionCatalog

    monkeypatch.chdir(tmp_path)
    venue = client()

    async def resting(order):
        order.status = OrderStatus.OPEN
        return order

    venue.place_order.side_effect = resting
    trader = build_trader(venue)
    await trader._executor.submit_signal(signal())
    venue.cancel_order.side_effect = OSError("venue cancellation failed")
    ActionCatalog(dry_run=False).execute({"type": "pause", "domain": "nfl"})
    await trader._apply_supervisor_controls()
    ack = next((tmp_path / "data/domain_controls/acks").glob("nfl-*.json"))
    assert json.loads(ack.read_text())["status"] == "cancellation_pending"
    assert len(trader._executor.get_active_orders()) == 1
    assert await trader._executor.submit_signal(signal()) is None


@pytest.mark.anyio
async def test_malformed_control_blocks_only_its_domain(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "data/domain_controls"
    directory.mkdir(parents=True)
    (directory / "nfl.json").write_text('{"paused": "false"}')
    trader = build_trader(client())
    assert await trader._executor.submit_signal(signal()) is None
    assert (await trader._executor.submit_signal(signal("mlb"))).status == OrderStatus.FILLED


@pytest.mark.anyio
async def test_ack_and_submission_use_the_same_canonical_domain(tmp_path, monkeypatch):
    import json

    from sibyl.architect.actions import ActionCatalog

    monkeypatch.chdir(tmp_path)
    venue = client()
    trader = build_trader(venue)

    async def resting(order):
        order.status = OrderStatus.OPEN
        return order

    venue.place_order.side_effect = resting
    mislabeled = signal("mlb")
    mislabeled.contract_id = "KXNFLGAME-26SEP20BUFNE-BUF"
    await trader._executor.submit_signal(mislabeled)
    venue.cancel_order.side_effect = OSError("venue unavailable")
    ActionCatalog(dry_run=False).execute({"type": "pause", "domain": "nfl"})
    await trader._apply_supervisor_controls()
    ack = next((tmp_path / "data/domain_controls/acks").glob("nfl-*.json"))
    assert json.loads(ack.read_text())["status"] == "cancellation_pending"


@pytest.mark.anyio
async def test_live_lifecycle_publishes_book_receipt_and_invalidates_before_teardown(
    tmp_path, monkeypatch
):
    import json

    monkeypatch.chdir(tmp_path)
    trader = build_trader(client())
    trader._config.checkpoint_path = str(tmp_path / "paper_nfl_state.json")
    trader._config_path = str(tmp_path / "nfl.toml")
    trader._sd_notify = None
    monkeypatch.setattr(trader, "_setup_signal_handlers", lambda: None)
    await trader.start()
    receipts = list((tmp_path / "data/domain_controls/runtime").glob("*.json"))
    assert len(receipts) == 1
    data = json.loads(receipts[0].read_text())
    assert data["book_id"] == str(tmp_path / "paper_nfl_state.json")
    assert data["domains"] == ["nfl"]
    assert data["state"] == "running"

    async def inspect_then_fail():
        assert json.loads(receipts[0].read_text())["state"] == "stopped"
        raise RuntimeError("strategy teardown failed")

    trader._strategy.on_stop.side_effect = inspect_then_fail
    with pytest.raises(RuntimeError, match="teardown"):
        await trader.stop()


@pytest.mark.anyio
async def test_pause_observation_is_bound_to_real_book_instance(tmp_path, monkeypatch):
    import json

    from sibyl.supervisor.domain_control import request_pause

    monkeypatch.chdir(tmp_path)
    trader = build_trader(client())
    trader._config.checkpoint_path = str(tmp_path / "paper_nfl_state.json")
    trader._config_path = str(tmp_path / "nfl.toml")
    trader._sd_notify = None
    monkeypatch.setattr(trader, "_setup_signal_handlers", lambda: None)
    await trader.start()
    try:
        request = request_pause("nfl", True, reason="test")
        await trader._apply_supervisor_controls()
        receipt = next((tmp_path / "data/domain_controls/runtime").glob("*.json"))
        data = json.loads(receipt.read_text())
        assert data["controls"]["nfl"]["revision"] == request["revision"]
        assert data["controls"]["nfl"]["status"] == "applied"
    finally:
        await trader.stop()
