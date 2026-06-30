"""Tests for the broker-independent simulation ports."""

from __future__ import annotations

from datetime import date

import pytest

from sibyl.execution.csp_executor.core import OrderIntent
from sibyl.execution.csp_executor.greeks import PositionGreeks
from sibyl.execution.csp_executor.settlement import OpenLot
from sibyl.execution.csp_executor.sim_ports import LedgerBookSource, NoopBroker


def _lot(ticker):
    return OpenLot(
        ticker=ticker,
        festina_run_id=90,
        occ_symbol=f"{ticker}260807P00280000",
        strike_cents=28000,
        quantity=1,
        premium_cents=84000,
        expiry=date(2026, 8, 7),
    )


@pytest.mark.anyio
async def test_ledger_book_source_builds_book_from_lots():
    src = LedgerBookSource(
        lambda: [_lot("AAPL"), _lot("MSFT")], sector_of={"AAPL": "Tech", "MSFT": "Tech"}
    )
    book = await src.current_book()
    assert book.active_tickers == frozenset({"AAPL", "MSFT"})
    assert book.active_sectors == ("Tech", "Tech")


@pytest.mark.anyio
async def test_ledger_book_source_unmapped_sector_default():
    src = LedgerBookSource(lambda: [_lot("ZZZ")])
    book = await src.current_book()
    assert book.active_sectors == ("_unmapped",)


@pytest.mark.anyio
async def test_noop_broker_refuses_to_place():
    intent = OrderIntent(
        ticker="AAPL",
        occ_symbol="AAPL260807P00280000",
        strike_cents=28000,
        expiry=date(2026, 8, 7),
        quantity=1,
        limit_price_cents=840,
        est_premium_cents=84000,
        greeks=PositionGreeks(1, -1, -1, 1),
    )
    with pytest.raises(RuntimeError, match="refusing to place"):
        await NoopBroker().sell_put(intent, client_order_id="csp-90-AAPL-20260807-28000")
