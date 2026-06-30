"""Tests for the Public.com chain/spot adapters."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from sibyl.execution.csp_executor.public_ports import (
    PublicChainSource,
    PublicSpotSource,
    build_put_chain,
    pick_expiry,
)

EXPIRY = date(2026, 8, 7)


def _quote(occ, strike, bid, ask, delta, iv, with_greeks=True):
    details = None
    if with_greeks:
        details = SimpleNamespace(
            strike_price=Decimal(str(strike)),
            greeks=SimpleNamespace(delta=Decimal(str(delta)), implied_volatility=Decimal(str(iv))),
        )
    return SimpleNamespace(
        instrument=SimpleNamespace(symbol=occ),
        bid=Decimal(str(bid)),
        ask=Decimal(str(ask)),
        option_details=details,
    )


def test_build_put_chain_maps_inline_greeks():
    good = _quote("AAPL260807P00280000", 280, 8.40, 8.90, -0.25, 0.30)
    chain = build_put_chain("AAPL", 31000, [good], EXPIRY)
    assert chain is not None
    p = chain.puts[0]
    assert p.occ_symbol == "AAPL260807P00280000"
    assert p.strike_cents == 28000
    assert p.bid_cents == 840 and p.ask_cents == 890
    assert p.delta == pytest.approx(-0.25) and p.iv == pytest.approx(0.30)


def test_build_put_chain_drops_no_bid_no_greeks_and_empties_to_none():
    nobid = _quote("AAPL260807P00210000", 210, 0.0, 1.50, -0.05, 0.9)
    nogreeks = _quote("AAPL260807P00220000", 220, 2.0, 2.5, 0, 0, with_greeks=False)
    good = _quote("AAPL260807P00280000", 280, 8.40, 8.90, -0.25, 0.30)
    chain = build_put_chain("AAPL", 31000, [nobid, nogreeks, good], EXPIRY)
    assert chain is not None and len(chain.puts) == 1
    assert build_put_chain("AAPL", 31000, [nobid, nogreeks], EXPIRY) is None  # nothing usable
    assert build_put_chain("AAPL", 0, [good], EXPIRY) is None  # no spot


def test_pick_expiry_closest_to_band_midpoint():
    today = date(2026, 6, 30)
    exps = ["2026-07-13", "2026-08-07", "2026-09-18"]  # 13d, 38d, 80d
    # window [21,60] midpoint 40.5 → 08-07 (38d) is the only one in-band
    assert pick_expiry(exps, today, 21, 60) == "2026-08-07"
    # nothing in a tight window
    assert pick_expiry(exps, today, 50, 55) is None
    # two in band → closest to midpoint (45) wins
    exps2 = ["2026-07-25", "2026-08-14"]  # 25d, 45d
    assert pick_expiry(exps2, today, 21, 60) == "2026-08-14"


class _FakeClient:
    def __init__(self, exp):
        self._exp = exp

    async def get_option_expirations(self, ticker):
        return [self._exp]

    async def get_options_chain(self, ticker, expiration):
        return SimpleNamespace(puts=[_quote("AAPL_P", 280, 8.40, 8.90, -0.25, 0.30)], calls=[])

    async def get_market_data(self, ticker):
        return SimpleNamespace(yes_bid_cents=30900, yes_ask_cents=31100, last_price_cents=31000)


@pytest.mark.anyio
async def test_chain_source_end_to_end():
    exp = (date.today() + timedelta(days=38)).isoformat()  # in [21,60] for real today
    chain = await PublicChainSource(_FakeClient(exp)).get_put_chain("AAPL", min_dte=21, max_dte=60)
    assert chain is not None
    assert chain.spot_cents == 31000  # mid of 30900/31100
    assert chain.puts[0].delta == pytest.approx(-0.25)


@pytest.mark.anyio
async def test_spot_source_uses_mid_then_last():
    exp = (date.today() + timedelta(days=38)).isoformat()
    assert await PublicSpotSource(_FakeClient(exp)).get_spot_cents("AAPL") == 31000


@pytest.mark.anyio
async def test_spot_falls_back_to_last_when_no_quote():
    class _NoQuote:
        async def get_market_data(self, ticker):
            return SimpleNamespace(yes_bid_cents=0, yes_ask_cents=0, last_price_cents=30500)

    assert await PublicSpotSource(_NoQuote()).get_spot_cents("AAPL") == 30500
