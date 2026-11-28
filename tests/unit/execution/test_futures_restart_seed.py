"""No paper futures order is placed on the 50c binary restart seed (#2479 F0b).

gmk, the 18:57Z restart on 2026-10-09 (``journalctl --user -u sibyl-paper-futures``):

* the factory's boot ``FuturesPriceFeed.update`` registered the front months real-dollar
  (``Registered contract VXV26 mid=1541c ... real_dollar``, ``ZBZ26 mid=10316c``);
* ``_restore_checkpoint`` then re-registered every held id missing from the config at a
  50c BINARY seed (``Registered contract VXV26 mid=50c``, ``ZBZ26 mid=50c``);
* cycle 1 ran TSMOM's orders before the feed's update, and the BUYs, capped at 99c,
  filled at 50c: ``order_filled: buy 1x ZBZ26 @50c``, ``buy 5x VXV26 @50c``.

Driven through the real composition: ``create_live_trader`` over the live
``configs/paper_futures.toml``, a checkpoint holding VXV26 -11 and ZBZ26 -1, the continuous
parquets the book reads, and ``LiveTrader._poll_cycle``. Only "today" is pinned: the
feed's day and TSMOM's clock, to the restart's.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from sibyl.cli.factory import _restore_checkpoint, create_live_trader
from sibyl.config.loader import _build_config, _load_toml
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.price_feed import FuturesPriceFeed
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.markets.base import Side
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.risk_manager import RiskCheckResult, RiskManager
from sibyl.trading.futures.tsmom_strategy import TSMOMStrategy
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import TradingStrategy

from ..pg_seal import seal_database

REPO = Path(__file__).resolve().parents[3]
AS_OF = datetime(2026, 10, 9, 18, 57, 56, tzinfo=UTC)
VX_SETTLE, ZB_SETTLE = 1508, 10316


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    seal = seal_database(monkeypatch)
    yield seal
    assert seal.reached_libpq == 0, "a connection attempt got past the seal to libpq"


def _series(start: int, end: int, n: int = 260) -> pd.DataFrame:
    days = [date(2025, 9, 1) + timedelta(days=i) for i in range(n)]
    px = [start + (end - start) * i // (n - 1) for i in range(n)]
    return pd.DataFrame(
        {
            "observation_date": days,
            "adjusted_settle_cents": px,
            "raw_settle_cents": px,
            "front_month": ["continuous"] * n,
        }
    )


def _lots(*lots: tuple[int, int]) -> list[list[int]]:
    return [[price, qty] for price, qty in lots]


def _compose(tmp_path: Path, monkeypatch) -> LiveTrader:
    """The book as gmk boots it, from its own config and a pre-restart checkpoint."""
    monkeypatch.chdir(tmp_path)  # data/futures and data/* resolve against the cwd
    futures = tmp_path / "data" / "futures"
    futures.mkdir(parents=True)
    _series(1_800, VX_SETTLE).to_parquet(futures / "VX_continuous.parquet")  # VX falls
    _series(ZB_SETTLE, ZB_SETTLE).to_parquet(futures / "ZB_continuous.parquet")  # ZB flat
    ckpt = tmp_path / "data" / "paper_futures_state.json"
    ckpt.write_text(
        json.dumps(
            {
                "initial_equity_cents": 10_000_000,
                "cash_cents": 10_219_905,
                "realized_pnl_cents": 205_005,
                "unrealized_pnl_cents": 0,
                "day_start_equity_cents": 10_000_000,
                "trade_count": 35,
                "winning_trades": 33,
                "positions": {
                    # The live legs of data/paper_futures_state.json before the restart.
                    "VXV26": {
                        "side": "sell",
                        "quantity": 11,
                        "fills_fifo": _lots((1544, 4), (1487, 1), (1639, 6)),
                        "mark_cents": 1541,
                    },
                    "ZBZ26": {
                        "side": "sell",
                        "quantity": 1,
                        "fills_fifo": _lots((10200, 1)),
                        "mark_cents": 10316,
                    },
                },
            }
        )
    )
    monkeypatch.setattr(FuturesPriceFeed, "_today", lambda self: AS_OF.date())
    cfg = _build_config(_load_toml(REPO / "configs" / "paper_futures.toml"))
    cfg.trader.checkpoint_path = str(ckpt)
    trader = create_live_trader(
        cfg, strategy="futures", domain="futures", exchange="ibkr", paper=True
    )
    assert isinstance(trader._strategy, TSMOMStrategy)
    trader._strategy._clock = lambda: AS_OF
    return trader


def _spy_placements(trader: LiveTrader, monkeypatch) -> list[tuple]:
    """Every order the paper client is asked to place, with the book it meets."""
    client = trader._client
    placed: list[tuple] = []
    real_place = client.place_order

    async def place(order):
        cid = order.contract_id
        placed.append(
            (
                cid,
                order.side.value,
                order.quantity,
                client.is_real_dollar(cid),
                client.current_mark_cents(cid),
            )
        )
        return await real_place(order)

    monkeypatch.setattr(client, "place_order", place)
    return placed


async def _fills(trader: LiveTrader) -> list[tuple[str, int, int]]:
    return [(f.contract_id, f.price_cents, f.quantity) for f in await trader._client.get_fills()]


# ---------------------------------------------------------------------------
# The gmk boot: the factory prices the front months, the restore must not undo it
# ---------------------------------------------------------------------------


@pytest.fixture
def current_loop():
    """A current, not-running event loop, as `sibyl run` has when it builds the book.

    The factory's boot price update runs only through ``asyncio.get_event_loop()`` on a
    loop that is not running; a worker an earlier test left with no current loop would
    skip it (that path is the next test's).
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield loop
    asyncio.set_event_loop(None)
    loop.close()


def test_cycle_one_after_a_restart_trades_on_the_real_dollar_book(
    tmp_path, monkeypatch, current_loop
):
    # Built OUTSIDE a running loop, as `sibyl run` builds it, so the factory's boot
    # price update runs (gmk: "Registered contract VXV26 mid=1541c ... real_dollar").
    trader = _compose(tmp_path, monkeypatch)
    client = trader._client
    assert isinstance(client, PaperMarketClient)
    held = ("VXV26", "ZBZ26")
    assert all(cid in trader._config.contract_ids for cid in held)  # added by the restore
    at_boot = [(client.is_real_dollar(c), client.current_mark_cents(c)) for c in held]

    placed = _spy_placements(trader, monkeypatch)
    current_loop.run_until_complete(trader._poll_cycle())

    # Nothing filled at the 50c seed: both BUYs filled at the real-dollar settle. (They
    # rested at a 99c buy cap until #2479 D1 kept that cap to binary contracts.)
    assert sorted(current_loop.run_until_complete(_fills(trader))) == [
        ("VXV26", VX_SETTLE, 5),
        ("ZBZ26", ZB_SETTLE, 1),
    ]
    # TSMOM's two orders went through on cycle 1, each against the real-dollar book.
    assert sorted(placed) == [
        ("VXV26", "buy", 5, True, VX_SETTLE),  # -11 live against a -6 target
        ("ZBZ26", "buy", 1, True, ZB_SETTLE),  # ZB flat, so the -1 is closed
    ]
    # Because the restore kept the boot prices of the held ids missing from the config.
    assert at_boot == [(True, VX_SETTLE), (True, ZB_SETTLE)]


# ---------------------------------------------------------------------------
# No boot price at all: the order path refuses until the feed has priced the contract
# ---------------------------------------------------------------------------


async def test_without_a_boot_price_no_order_until_the_feed_prices_it(
    tmp_path, monkeypatch, caplog
):
    # Built INSIDE a running loop: the factory skips its boot price update ("Will update
    # on first poll cycle"), so every held id is the restore's 50c binary seed at cycle 1.
    trader = _compose(tmp_path, monkeypatch)
    client = trader._client
    assert [client.is_real_dollar(c) for c in ("VXV26", "ZBZ26")] == [False, False]
    assert [client.current_mark_cents(c) for c in ("VXV26", "ZBZ26")] == [50, 50]
    placed = _spy_placements(trader, monkeypatch)

    caplog.set_level(logging.WARNING, logger="sibyl.execution.live_trader")
    await trader._poll_cycle()

    # Cycle 1: never filled at 50c, never placed, refused; the feed then priced them.
    assert await _fills(trader) == []
    assert placed == []
    refused = [r.getMessage() for r in caplog.records if "#2479 F0b" in r.getMessage()]
    assert len(refused) == 2
    assert all(any(cid in m for m in refused) for cid in ("VXV26", "ZBZ26"))
    blocked = [(s["contract_id"], s["reason"]) for s in trader._cycle_signals]
    assert sorted(blocked) == [("VXV26", "futures_unpriced"), ("ZBZ26", "futures_unpriced")]
    assert trader._signals_blocked == 2
    assert "VXV26" not in trader._signal_registry  # a refused signal is not registered
    assert [client.current_mark_cents(c) for c in ("VXV26", "ZBZ26")] == [VX_SETTLE, ZB_SETTLE]

    await trader._poll_cycle()

    # Cycle 2: the same orders go through, against the real-dollar book.
    assert sorted(placed) == [
        ("VXV26", "buy", 5, True, VX_SETTLE),
        ("ZBZ26", "buy", 1, True, ZB_SETTLE),
    ]
    # Filled at the real-dollar settle, never at 50c (a 99c buy cap rested them, D1).
    assert sorted(await _fills(trader)) == [("VXV26", VX_SETTLE, 5), ("ZBZ26", ZB_SETTLE, 1)]


# ---------------------------------------------------------------------------
# The guard, at the unit, and what it must leave alone
# ---------------------------------------------------------------------------


def _trader(client) -> tuple[LiveTrader, AsyncMock]:
    risk = MagicMock(spec=RiskManager)
    risk.check_signal.side_effect = lambda s, **kw: RiskCheckResult(approved=True, signal=s)
    executor = AsyncMock(spec=TradeExecutor)
    executor.submit_signal.return_value = None
    trader = LiveTrader(
        config=LiveTraderConfig(mode="paper", contract_ids=[]),
        client=client,
        strategy=AsyncMock(spec=TradingStrategy),
        risk_manager=risk,
        executor=executor,
        pnl_tracker=PnLTracker(initial_equity_cents=10_000_000),
    )
    trader._cycle_signals = []
    return trader, executor


def _signal(cid: str, domain: str, price: int = 1508) -> Signal:
    return Signal(
        contract_id=cid,
        side=Side.BUY,
        quantity=5,
        price_cents=price,
        edge_cents=6,
        model_prob=0.56,
        confidence=0.3,
        strategy="tsmom",
        domain=domain,
    )


async def test_an_unpriced_futures_contract_is_refused_and_logged_once(caplog) -> None:
    client = PaperMarketClient(initial_balance_cents=10_000_000)
    client.register_contract("VXV26", mid_price_cents=50)  # the restart seed
    trader, executor = _trader(client)
    caplog.set_level(logging.WARNING, logger="sibyl.execution.live_trader")

    await trader._process_cycle_signals([_signal("VXV26", "futures")] * 2)

    executor.submit_signal.assert_not_awaited()
    assert trader._signals_blocked == 2
    assert sum("#2479 F0b" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize(
    ("cid", "domain", "client_kind"),
    [
        ("KXHIGHCHI-26OCT09-B75.5", "weather", "paper"),  # a binary Kalshi cell
        ("KXBTCD-26OCT0917-T120000", "crypto", "paper"),
        ("VXV26", "futures", "live"),  # a venue client prices its own book
    ],
)
async def test_what_the_guard_leaves_alone_still_reaches_the_executor(
    cid: str, domain: str, client_kind: str
) -> None:
    if client_kind == "paper":
        client = PaperMarketClient(initial_balance_cents=10_000_000)
        client.register_contract(cid, mid_price_cents=50)  # binary: never real-dollar
    else:
        client = AsyncMock(spec=["get_positions", "place_order"])
    trader, executor = _trader(client)

    await trader._process_cycle_signals([_signal(cid, domain, price=50)])

    executor.submit_signal.assert_awaited_once()
    assert trader._signals_blocked == 0


def test_a_kalshi_book_restore_still_seeds_a_missing_held_contract_at_50c(
    tmp_path, monkeypatch
) -> None:
    """Binary contracts are never real-dollar, so the restore's seed is unchanged for them."""
    cid = "KXHIGHCHI-26OCT09-B75.5"
    tracker = PnLTracker(initial_equity_cents=100_000)
    tracker.record_fill(cid, Side.YES, 40, 3)
    ckpt = tmp_path / "paper_weather_state.json"
    tracker.save_checkpoint(ckpt)
    monkeypatch.setattr(
        "sibyl.cli.factory._refuse_boot_while_an_action_is_in_flight", lambda *a, **k: None
    )
    client = PaperMarketClient(initial_balance_cents=100_000)
    config = LiveTraderConfig(mode="paper", checkpoint_path=str(ckpt), contract_ids=[])

    _restore_checkpoint(
        config,
        PnLTracker(initial_equity_cents=100_000),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        client,
        True,
    )

    assert config.contract_ids == [cid]
    assert (client.current_mark_cents(cid), client.is_real_dollar(cid)) == (50, False)
