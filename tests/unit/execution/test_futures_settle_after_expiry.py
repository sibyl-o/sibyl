"""The futures settler never closes a leg at a mark that is not a settlement price (#2479 D2).

``LiveTrader._settle_expired`` closes a resolved futures position at the paper client's
CURRENT mark. ``FuturesPriceFeed`` carries a held contract past its last trading day at
cost, so a settle that missed the last trading day would close it there and book zero
realized P&L for good (round-1 panel, MUST 2). After a restart every held id is a 50c
binary seed until the feed's first update, and ``_settle_expired`` runs before it: a
binary mark sent a futures id down the binary settle path, where the client dropped the
leg, the tracker kept it at the 50c seed, and a "+0c" settlement spent the registry
entry (the restart question; reproduced at 70d84995).

Driven end to end: the settler ``cli/factory.py`` wires (the real registry, a parquet
series), the real ``FuturesPriceFeed``, ``PaperMarketClient`` and ``PnLTracker``, and
``LiveTrader._settle_expired``. VXU26's last trading day is 2026-09-16 by the registry's
VIX rule. The settler dates "today" off the wall clock, which is past it; the feed's
``as_of`` says which day the cycle is.
"""

from __future__ import annotations

import logging
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pandas as pd

from sibyl.cli import factory
from sibyl.cli.factory import _make_futures_settler
from sibyl.config.schema import SibylConfig
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.price_feed import FuturesPriceFeed
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.markets.base import Side
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.strategy import TradingStrategy

VXU26_LTD = date(2026, 9, 16)
AFTER = date(2026, 10, 9)
# The shape LiveTrader._process_cycle_signals registers for a TSMOM order.
REGISTRY_ENTRY = {"side": "sell", "price_cents": 1720, "quantity": 3, "domain": "futures"}


def _book(tmp_path, *, as_of: date):
    pd.DataFrame(
        {
            "observation_date": [date(2026, 9, 15), date(2026, 9, 16), date(2026, 10, 8)],
            "adjusted_settle_cents": [1530, 1520, 1508],
            "raw_settle_cents": [1530, 1520, 1508],
            "front_month": ["continuous"] * 3,
        }
    ).to_parquet(tmp_path / "VX_continuous.parquet")
    tracker = PnLTracker(initial_equity_cents=10_000_000)
    tracker.record_fill("VXU26", Side.SELL, 1720, 3)
    client = PaperMarketClient(initial_balance_cents=10_000_000, ioc_mode=False)
    client.register_contract("VXU26", mid_price_cents=50)  # the factory's restart seed
    client.sync_positions_from_local(tracker.open_positions)
    trader = LiveTrader(
        config=LiveTraderConfig(mode="paper", contract_ids=["VXU26"]),
        client=client,
        strategy=AsyncMock(spec=TradingStrategy),
        risk_manager=MagicMock(spec=RiskManager),
        executor=AsyncMock(spec=TradeExecutor),
        pnl_tracker=tracker,
    )
    trader._signal_registry["VXU26"] = dict(REGISTRY_ENTRY)  # it survived
    trader._contract_settler = _make_futures_settler(
        trader._signal_registry, client=client, data_dir=str(tmp_path)
    )
    return trader, tracker, client, FuturesPriceFeed(client, parquet_dir=str(tmp_path), as_of=as_of)


async def _still_open(trader, tracker, client) -> None:
    assert tracker.position_quantity("VXU26") == 3
    assert [(p.contract_id, p.quantity) for p in await client.get_positions()] == [("VXU26", 3)]
    assert tracker.realized_pnl_cents == 0
    assert "VXU26" not in trader._settled_contract_ids
    assert "VXU26" in trader._signal_registry
    assert trader._position_settle_pending == {"VXU26"}


async def test_a_restart_seed_never_takes_the_binary_settle_path(tmp_path) -> None:
    trader, tracker, client, _feed = _book(tmp_path, as_of=AFTER)
    trader._settle_expired()  # the first cycle after a restart, before the feed's update
    await _still_open(trader, tracker, client)
    assert trader._config.contract_ids == ["VXU26"]  # still priced by the feed


async def test_a_quarantined_leg_is_never_closed_at_its_carry(tmp_path, caplog) -> None:
    trader, tracker, client, feed = _book(tmp_path, as_of=AFTER)
    await feed.update(["VXU26"])  # past its last trading day: halted, carried at cost
    assert (client.current_mark_cents("VXU26"), client.is_halted("VXU26")) == (1720, True)

    with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
        trader._settle_expired()  # the registry entry survived, so the settler resolves it
        trader._settle_expired()

    await _still_open(trader, tracker, client)
    said = [m for r in caplog.records if "left open" in (m := r.getMessage())]
    assert len(said) == 1 and "VXU26" in said[0] and "#2479 D2" in said[0]  # once, not per cycle


def test_the_futures_book_hands_the_settler_its_paper_client(tmp_path, monkeypatch) -> None:
    # The settler can only refuse a mark it can see: production wires it to the
    # trader's own client.
    trader, _tracker, client, _feed = _book(tmp_path, as_of=AFTER)
    seen: dict = {}
    monkeypatch.setattr(
        factory, "_make_futures_settler", lambda reg, **kw: seen.update(reg=reg, **kw)
    )
    factory._wire_optional_modules(
        trader,
        SibylConfig(),
        trader._strategy,
        "tsmom",
        ["futures"],
        MagicMock(),
        *[None] * 4,
        True,
    )
    assert seen["client"] is client and seen["reg"] is trader._signal_registry


async def _settled_at_the_live_mark(trader, tracker, client) -> None:
    assert tracker.position_quantity("VXU26") == 0
    assert await client.get_positions() == []
    assert tracker.realized_pnl_cents == (1720 - 1508) * 3
    assert "VXU26" in trader._settled_contract_ids


async def test_on_its_last_trading_day_a_running_book_settles_at_the_live_mark(tmp_path) -> None:
    # Control, unchanged from before: on its last trading day VXU26 is the VX front
    # month, which the feed prices at the VX settle. The settle closes it there.
    trader, tracker, client, feed = _book(tmp_path, as_of=VXU26_LTD)
    await feed.update(["VXU26"])
    assert client.current_mark_cents("VXU26") == 1508
    trader._settle_expired()
    await _settled_at_the_live_mark(trader, tracker, client)


async def test_a_restart_on_the_last_trading_day_waits_one_cycle_for_the_feed(tmp_path) -> None:
    # Before, the restart seed took the binary path here too: the client dropped the
    # leg, a "+0c" settlement spent the registry entry, and the tracker kept the
    # position with nothing left to settle it.
    trader, tracker, client, feed = _book(tmp_path, as_of=VXU26_LTD)
    trader._settle_expired()
    await _still_open(trader, tracker, client)

    await feed.update(["VXU26"])
    trader._settle_expired()
    await _settled_at_the_live_mark(trader, tracker, client)
