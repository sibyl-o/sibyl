"""Tests for IBKR options chain + Greeks helpers."""

from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.exchanges.ibkr.options import (
    OptionExpiry,
    OptionGreeksSnapshot,
    _safe,
    get_option_chain,
    get_option_greeks_snapshot,
    subscribe_option_greeks,
)


# --- _safe sentinel handling ------------------------------------------


def test_safe_passes_through_finite():
    assert _safe(0.5) == 0.5


def test_safe_nans_none():
    assert math.isnan(_safe(None))


def test_safe_nans_ibkr_sentinel_minus_one():
    assert math.isnan(_safe(-1.0))


def test_safe_nans_ibkr_sentinel_minus_hundred():
    assert math.isnan(_safe(-100.0))


def test_safe_nans_garbage():
    assert math.isnan(_safe("not a number"))


# --- get_option_chain --------------------------------------------------


@pytest.mark.anyio
async def test_get_option_chain_no_qualified(monkeypatch):
    ib = MagicMock()
    ib.qualifyContractsAsync = AsyncMock(return_value=[])

    # Patch the IBStock import to a lightweight stand-in so we don't
    # require ib_async at test time.
    import sibyl.exchanges.ibkr.options as opts_mod

    fake_ib_async = SimpleNamespace(
        Stock=MagicMock(return_value=SimpleNamespace(conId=0)),
    )
    monkeypatch.setitem(__import__("sys").modules, "ib_async", fake_ib_async)

    result = await get_option_chain(ib, "AAPL")
    assert result == []


@pytest.mark.anyio
async def test_get_option_chain_filters_exchange(monkeypatch):
    ib = MagicMock()
    qualified_stock = SimpleNamespace(conId=12345)
    ib.qualifyContractsAsync = AsyncMock(return_value=[qualified_stock])
    ib.reqSecDefOptParamsAsync = AsyncMock(
        return_value=[
            SimpleNamespace(
                exchange="SMART",
                expirations={"20260620", "20260815"},
                strikes={150.0, 155.0, 160.0},
                multiplier="100",
            ),
            SimpleNamespace(
                exchange="CBOE",
                expirations={"20260620"},
                strikes={150.0},
                multiplier="100",
            ),
        ]
    )

    fake_ib_async = SimpleNamespace(
        Stock=MagicMock(return_value=SimpleNamespace(conId=0)),
    )
    monkeypatch.setitem(__import__("sys").modules, "ib_async", fake_ib_async)

    chain = await get_option_chain(ib, "AAPL")
    # SMART filter keeps 2 expiries, drops the CBOE row
    assert len(chain) == 2
    assert all(e.exchange == "SMART" for e in chain)
    # Sorted ascending
    assert chain[0].expiry == "20260620"
    assert chain[1].expiry == "20260815"
    # Strikes sorted
    assert chain[0].strikes == (150.0, 155.0, 160.0)


# --- get_option_greeks_snapshot ---------------------------------------


@pytest.mark.anyio
async def test_get_option_greeks_snapshot_invalid_right():
    ib = MagicMock()
    with pytest.raises(ValueError, match="must be 'C' or 'P'"):
        await get_option_greeks_snapshot(ib, "AAPL", "20260620", 150.0, "X")


@pytest.mark.anyio
async def test_get_option_greeks_snapshot_unqualified(monkeypatch):
    ib = MagicMock()
    ib.qualifyContractsAsync = AsyncMock(return_value=[])

    fake_ib_async = SimpleNamespace(
        Option=MagicMock(return_value=SimpleNamespace()),
    )
    monkeypatch.setitem(__import__("sys").modules, "ib_async", fake_ib_async)

    snap = await get_option_greeks_snapshot(ib, "AAPL", "20260620", 150.0, "C")
    assert snap.underlying == "AAPL"
    assert snap.bid == 0.0
    assert math.isnan(snap.delta)


@pytest.mark.anyio
async def test_get_option_greeks_snapshot_with_greeks(monkeypatch):
    ib = MagicMock()
    qualified = SimpleNamespace(conId=98765)
    ib.qualifyContractsAsync = AsyncMock(return_value=[qualified])

    ticker = SimpleNamespace(
        bid=1.50,
        ask=1.55,
        last=1.52,
        modelGreeks=SimpleNamespace(
            impliedVol=0.25,
            delta=0.55,
            gamma=0.01,
            vega=0.12,
            theta=-0.04,
            undPrice=151.0,
        ),
    )
    ib.reqMktData = MagicMock(return_value=ticker)

    fake_ib_async = SimpleNamespace(
        Option=MagicMock(return_value=SimpleNamespace()),
    )
    monkeypatch.setitem(__import__("sys").modules, "ib_async", fake_ib_async)

    snap = await get_option_greeks_snapshot(
        ib, "AAPL", "20260620", 150.0, "C", timeout=0.5
    )
    assert snap.bid == 1.50
    assert snap.ask == 1.55
    assert snap.delta == 0.55
    assert snap.iv == 0.25
    assert snap.underlying_price == 151.0


@pytest.mark.anyio
async def test_get_option_greeks_snapshot_handles_minus_one_sentinel(monkeypatch):
    """IBKR's -1 = unavailable should become NaN."""
    ib = MagicMock()
    qualified = SimpleNamespace(conId=98765)
    ib.qualifyContractsAsync = AsyncMock(return_value=[qualified])

    ticker = SimpleNamespace(
        bid=1.50,
        ask=1.55,
        last=1.52,
        modelGreeks=SimpleNamespace(
            impliedVol=-1.0,
            delta=-1.0,
            gamma=0.01,
            vega=0.12,
            theta=-0.04,
            undPrice=151.0,
        ),
    )
    ib.reqMktData = MagicMock(return_value=ticker)

    fake_ib_async = SimpleNamespace(
        Option=MagicMock(return_value=SimpleNamespace()),
    )
    monkeypatch.setitem(__import__("sys").modules, "ib_async", fake_ib_async)

    snap = await get_option_greeks_snapshot(
        ib, "AAPL", "20260620", 150.0, "C", timeout=0.5
    )
    assert math.isnan(snap.iv)
    assert math.isnan(snap.delta)
    assert snap.gamma == 0.01  # untouched


# --- subscribe_option_greeks ------------------------------------------


class _UpdateEvent:
    """Tiny stand-in for ib_async's Event class."""

    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        if handler in self.handlers:
            self.handlers.remove(handler)
        return self

    def fire(self, ticker):
        for h in list(self.handlers):
            h(ticker)


@pytest.mark.anyio
async def test_subscribe_option_greeks_callback_fires(monkeypatch):
    ib = MagicMock()
    qualified = SimpleNamespace(conId=98765)
    ib.qualifyContractsAsync = AsyncMock(return_value=[qualified])

    ticker = SimpleNamespace(
        bid=1.50,
        ask=1.55,
        last=1.52,
        updateEvent=_UpdateEvent(),
        modelGreeks=SimpleNamespace(
            impliedVol=0.30,
            delta=0.50,
            gamma=0.01,
            vega=0.12,
            theta=-0.04,
            undPrice=151.0,
        ),
    )
    ib.reqMktData = MagicMock(return_value=ticker)
    ib.cancelMktData = MagicMock()

    fake_ib_async = SimpleNamespace(
        Option=MagicMock(return_value=SimpleNamespace()),
    )
    monkeypatch.setitem(__import__("sys").modules, "ib_async", fake_ib_async)

    received: list[OptionGreeksSnapshot] = []
    sub = await subscribe_option_greeks(
        ib, "AAPL", "20260620", 150.0, "C", received.append
    )

    # Simulate an ib tick
    ticker.updateEvent.fire(ticker)
    assert len(received) == 1
    assert received[0].delta == 0.50

    await sub.unsubscribe()
    ib.cancelMktData.assert_called_once()
    # Handler unbound
    assert ticker.updateEvent.handlers == []


def test_option_expiry_dataclass_immutable():
    e = OptionExpiry(expiry="20260620", strikes=(150.0,), exchange="SMART", multiplier=100)
    with pytest.raises(Exception):
        e.expiry = "20260815"  # frozen=True
