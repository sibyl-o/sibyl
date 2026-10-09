"""FuturesPriceFeed quarantines a held contract past its last trading day (#2479 D2).

The feed's pass 2 used to price EVERY passed contract at its root's latest continuous
settle, so a held VXN26 (settled 2026-07-22) was re-marked every cycle at today's VX
price. The index book's checkpoint carried +12,300¢ of its 13,225¢ unrealized P&L on
three settled VX months. A quarantined contract is now carried at cost (zero
unrealized) and never re-marked, until a provenance final settlement restates it. No
such source exists locally: the continuous parquet is a yfinance ``=F`` series, ^VIX
spot for VX, stamped ``front_month="continuous"``.

The books are booted the way ``cli/factory.py`` boots them: PnLTracker from the
checkpoint, every held contract missing from the config seeded at 50¢ binary, positions
synced into the paper client, then one feed update over config + held ids, then marks
read the way ``LiveTrader._poll_cycle`` reads them (``current_mark_cents``).
"""

from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest

from sibyl.execution.price_feed import FuturesPriceFeed
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker

AS_OF = date(2026, 10, 9)

# The scalar fields and positions of data/paper_futures_state.json on gmk, 2026-10-09.
INDEX_CHECKPOINT = {
    "initial_equity_cents": 10_000_000,
    "cash_cents": 10_219_905,
    "realized_pnl_cents": 187_448,
    "unrealized_pnl_cents": 13_225,
    "day_start_equity_cents": 10_000_000,
    "trade_count": 35,
    "winning_trades": 33,
    "positions": {
        "VXN26": {"side": "buy", "quantity": 5, "fills_fifo": [[50, 5]]},
        "VXQ26": {"side": "buy", "quantity": 3, "fills_fifo": [[50, 1], [50, 1], [50, 1]]},
        "VXU26": {"side": "sell", "quantity": 3, "fills_fifo": [[1720, 3]]},
        "VXV26": {"side": "sell", "quantity": 11, "fills_fifo": [[1544, 4], [1487, 1], [1639, 6]]},
        "ZBZ26": {"side": "sell", "quantity": 1, "fills_fifo": [[10200, 1]]},
    },
}
INDEX_CONFIG_IDS = ["ESM26", "MESM26", "ZNM26", "ZBM26", "VXM26"]
INDEX_SETTLES = {"VX": 1508, "ZB": 10184, "ZN": 11200, "ES": 754_950, "MES": 754_950}

# data/paper_futures_commodity_state.json on gmk, 2026-10-09.
COMMODITY_CHECKPOINT = {
    "initial_equity_cents": 50_000_000,
    "cash_cents": 50_004_309,
    "realized_pnl_cents": 744,
    "unrealized_pnl_cents": -51,
    "day_start_equity_cents": 50_000_000,
    "trade_count": 4,
    "winning_trades": 4,
    "positions": {
        "NGN26": {"side": "sell", "quantity": 10, "fills_fifo": [[322, 10]]},
        "6EZ26": {"side": "sell", "quantity": 3, "fills_fifo": [[115, 3]]},
    },
}
COMMODITY_CONFIG_IDS = ["CLN26", "NGN26", "GCM26", "SIN26", "HGN26", "ZCN26", "ZSN26", "6EM26"]
COMMODITY_SETTLES = {"NG": 328, "6E": 112, "CL": 9000, "GC": 415_000, "SI": 6000, "HG": 670}
COMMODITY_SETTLES |= {"ZC": 420, "ZS": 1000}


def _boot(tmp_path, checkpoint, config_ids, settles, *, as_of=AS_OF):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(checkpoint))
    for root, cents in settles.items():
        pd.DataFrame({"adjusted_settle_cents": [cents - 5, cents]}).to_parquet(
            tmp_path / f"{root}_continuous.parquet"
        )
    tracker = PnLTracker.from_checkpoint(path)
    client = PaperMarketClient(initial_balance_cents=checkpoint["cash_cents"], ioc_mode=False)
    held = tracker.open_position_ids
    missing = sorted(held - set(config_ids))
    for cid in config_ids + missing:
        client.register_contract(cid, mid_price_cents=50)  # the factory's boot seed
    client.sync_positions_from_local(tracker.open_positions)
    feed = FuturesPriceFeed(client, parquet_dir=str(tmp_path), as_of=as_of)
    return tracker, client, feed, config_ids + missing


async def _cycle(tracker, client, feed, contract_ids) -> dict[str, int]:
    await feed.update(contract_ids)
    marks = {cid: client.current_mark_cents(cid) for cid in tracker.open_position_ids}
    tracker.update_unrealized_from_market(marks)  # type: ignore[arg-type]
    return marks  # type: ignore[return-value]


def test_fixture_reproduces_the_checkpoint_unrealized(tmp_path) -> None:
    # The fixture models the source: marking every VX month at the VX settle and ZB at
    # its own reproduces the checkpoint's own unrealized_pnl_cents to the cent.
    tracker, *_ = _boot(tmp_path, INDEX_CHECKPOINT, INDEX_CONFIG_IDS, INDEX_SETTLES)
    tracker.update_unrealized_from_market(
        {"VXN26": 1508, "VXQ26": 1508, "VXU26": 1508, "VXV26": 1508, "ZBZ26": 10184}
    )
    assert tracker.unrealized_pnl_cents == INDEX_CHECKPOINT["unrealized_pnl_cents"]


async def test_index_book_expired_vx_months_are_carried_at_cost(tmp_path) -> None:
    tracker, client, feed, ids = _boot(tmp_path, INDEX_CHECKPOINT, INDEX_CONFIG_IDS, INDEX_SETTLES)
    marks = await _cycle(tracker, client, feed, ids)

    # Live legs keep their real marks; settled VX months are carried at cost.
    assert marks == {"VXN26": 50, "VXQ26": 50, "VXU26": 1720, "VXV26": 1508, "ZBZ26": 10184}
    # Unrealized is the two live legs only: VXV26 (+909) and ZBZ26 (+16).
    assert tracker.unrealized_pnl_cents == 925
    # Carried at cost is not the 50c boot seed: the market is real-dollar, so a 1720c
    # short can't be marked at a binary 50c (+5,010c of fiction).
    assert client.is_real_dollar("VXU26")
    assert feed.quarantined_contract_ids == {"VXN26", "VXQ26", "VXU26"}


async def test_commodity_book_expired_ng_is_carried_at_cost(tmp_path) -> None:
    tracker, client, feed, ids = _boot(
        tmp_path, COMMODITY_CHECKPOINT, COMMODITY_CONFIG_IDS, COMMODITY_SETTLES
    )
    marks = await _cycle(tracker, client, feed, ids)
    # 6EZ26 is live (6E rule: LTD 2026-12-14), so it keeps its real mark.
    assert marks == {"NGN26": 322, "6EZ26": 112}
    assert tracker.unrealized_pnl_cents == 9  # 6E only; the checkpoint carried -51
    assert feed.quarantined_contract_ids == {"NGN26"}


async def test_a_running_book_stops_re_marking_an_expired_month(tmp_path) -> None:
    # Mid-process the contract is already real-dollar at the front-month price.
    tracker, client, feed, ids = _boot(tmp_path, INDEX_CHECKPOINT, INDEX_CONFIG_IDS, INDEX_SETTLES)
    client.register_contract("VXN26", mid_price_cents=1508, real_dollar=True)
    marks = await _cycle(tracker, client, feed, ids)
    assert marks["VXN26"] == 50


async def test_an_unheld_expired_config_month_is_not_re_marked(tmp_path) -> None:
    tracker, client, feed, ids = _boot(tmp_path, INDEX_CHECKPOINT, INDEX_CONFIG_IDS, INDEX_SETTLES)
    await _cycle(tracker, client, feed, ids)
    # VXM26 (settled 2026-06-17) is in the config and nobody holds it: left alone,
    # never re-priced at today's VX settle.
    assert client.current_mark_cents("VXM26") == 50
    assert not client.is_real_dollar("VXM26")
    assert "VXM26" not in feed.quarantined_contract_ids


@pytest.mark.parametrize(
    ("as_of", "vxv26_mark", "quarantined"),
    [
        (date(2026, 10, 21), 1508, False),  # VXV26's last trading day: still live
        (date(2026, 10, 22), 1590, True),  # the day after: carried at cost
    ],
)
async def test_the_expiry_bound_from_both_sides(tmp_path, as_of, vxv26_mark, quarantined) -> None:
    tracker, client, feed, ids = _boot(
        tmp_path, INDEX_CHECKPOINT, INDEX_CONFIG_IDS, INDEX_SETTLES, as_of=as_of
    )
    marks = await _cycle(tracker, client, feed, ids)
    assert marks["VXV26"] == vxv26_mark
    assert ("VXV26" in feed.quarantined_contract_ids) is quarantined


async def test_a_live_back_month_is_still_priced(tmp_path) -> None:
    # Control: a held LIVE month that is not the front month keeps pass-2 pricing.
    checkpoint = {
        **INDEX_CHECKPOINT,
        "positions": {"VXX26": {"side": "sell", "quantity": 2, "fills_fifo": [[1600, 2]]}},
    }
    tracker, client, feed, ids = _boot(tmp_path, checkpoint, INDEX_CONFIG_IDS, INDEX_SETTLES)
    marks = await _cycle(tracker, client, feed, ids)
    assert marks == {"VXX26": 1508}
    assert feed.quarantined_contract_ids == set()


async def test_an_undatable_held_month_is_priced_as_before(tmp_path) -> None:
    # F is outside ES's H/M/U/Z cycle, so the registry cannot date ESF27. Undatable is
    # not expired: it keeps pass-2 pricing (the pre-quarantine behaviour), never a guess.
    checkpoint = {
        **INDEX_CHECKPOINT,
        "positions": {"ESF27": {"side": "buy", "quantity": 1, "fills_fifo": [[750_000, 1]]}},
    }
    tracker, client, feed, ids = _boot(tmp_path, checkpoint, INDEX_CONFIG_IDS, INDEX_SETTLES)
    marks = await _cycle(tracker, client, feed, ids)
    assert marks == {"ESF27": 754_950}
    assert feed.quarantined_contract_ids == set()
