"""Tests for the Alpaca adapters — pure OCC/chain helpers + fake-client wiring."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from sibyl.execution.csp_executor.alpaca_ports import (
    AlpacaBookSource,
    AlpacaBroker,
    AlpacaChainSource,
    _RawContract,
    build_chain,
    occ_is_put,
    parse_occ_underlying,
)
from sibyl.execution.csp_executor.core import OrderIntent
from sibyl.execution.csp_executor.greeks import PositionGreeks

OCC = "AAPL260803P00092000"


def test_parse_occ_underlying():
    assert parse_occ_underlying(OCC) == "AAPL"
    assert parse_occ_underlying("MSFT260821C00400000") == "MSFT"
    assert parse_occ_underlying("AAPL") is None  # equity ticker, not an option
    assert parse_occ_underlying("") is None


def test_occ_is_put():
    assert occ_is_put(OCC)
    assert not occ_is_put("AAPL260803C00092000")


def test_build_chain_drops_no_bid_and_empties_to_none():
    good = _RawContract(
        OCC, "2026-08-03", 92.0, bid_price=1.20, ask_price=1.30, iv=0.30, delta=-0.25
    )
    nobid = _RawContract(
        "AAPL260803P00080000",
        "2026-08-03",
        80.0,
        bid_price=0.0,
        ask_price=0.10,
        iv=0.30,
        delta=-0.10,
    )
    chain = build_chain("AAPL", 10000, [good, nobid])
    assert chain is not None
    assert len(chain.puts) == 1
    assert chain.puts[0].strike_cents == 9200
    assert chain.puts[0].bid_cents == 120
    assert chain.puts[0].ask_cents == 130  # ask threaded through for the spread gate
    # nothing usable → None
    assert build_chain("AAPL", 10000, [nobid]) is None
    assert build_chain("AAPL", 0, [good]) is None  # no spot


class _FakeClient:
    async def get_options_chain(self, ticker, **kw):
        return [SimpleNamespace(symbol=OCC, expiration_date="2026-08-03", strike_price=92.0)]

    async def get_options_snapshot(self, symbols):
        return {
            OCC: SimpleNamespace(
                bid_price=1.20, ask_price=1.30, implied_volatility=0.30, delta=-0.25
            )
        }

    async def get_batch_quotes(self, tickers):
        return {"AAPL": SimpleNamespace(bid_price=99.0, ask_price=101.0)}

    async def get_positions(self):
        return [SimpleNamespace(contract_id=OCC, side=SimpleNamespace(value="sell"), quantity=1)]

    async def place_options_order(self, **kw):
        self.last = kw
        return SimpleNamespace(id="ord-1", status="accepted")


@pytest.mark.anyio
async def test_chain_source_assembles_chain():
    chain = await AlpacaChainSource(_FakeClient()).get_put_chain("AAPL", min_dte=21, max_dte=60)
    assert chain is not None
    assert chain.spot_cents == 10000  # mid of 99/101
    assert chain.puts[0].delta == -0.25 and chain.puts[0].iv == 0.30
    assert chain.puts[0].ask_cents == 130


@pytest.mark.anyio
async def test_book_source_detects_short_put():
    book = await AlpacaBookSource(_FakeClient(), sector_of={"AAPL": "Tech"}).current_book()
    assert book.active_tickers == frozenset({"AAPL"})
    assert book.active_sectors == ("Tech",)


@pytest.mark.anyio
async def test_book_source_ignores_long_put():
    class _LongPut(_FakeClient):
        async def get_positions(self):
            return [SimpleNamespace(contract_id=OCC, side=SimpleNamespace(value="buy"), quantity=1)]

    book = await AlpacaBookSource(_LongPut()).current_book()
    assert book.active_tickers == frozenset()


@pytest.mark.anyio
async def test_broker_sells_put():
    intent = OrderIntent(
        ticker="AAPL",
        occ_symbol=OCC,
        strike_cents=9200,
        expiry=date(2026, 8, 3),
        quantity=1,
        limit_price_cents=120,
        est_premium_cents=12000,
        greeks=PositionGreeks(1, -1, -1, 1),
    )
    res = await AlpacaBroker(_FakeClient()).sell_put(
        intent, client_order_id="csp-90-AAPL-20260803-9200"
    )
    assert res.accepted is True
    assert res.broker_order_id == "ord-1"
