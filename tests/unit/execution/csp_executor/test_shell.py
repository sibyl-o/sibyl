"""Tests for the FestinaCSPExecutor orchestrator — fakes for every port."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from sibyl.execution.csp_executor.conviction import (
    Conviction,
    ConvictionSnapshot,
    StaleConvictionError,
)
from sibyl.execution.csp_executor.core import (
    BookState,
    ChainData,
    OptionQuote,
)
from sibyl.execution.csp_executor.ports import ExecResult, OrderResult, client_order_id
from sibyl.execution.csp_executor.shell import FestinaCSPExecutor

NOW = datetime(2026, 6, 29, 15, 0, tzinfo=UTC)
EXPIRY = date(2026, 8, 3)


class _FixedClock:
    def now(self) -> datetime:
        return NOW


class _Conviction:
    def __init__(self, lines, run_id=90, exc=None):
        self._snap = ConvictionSnapshot(run_id=run_id, run_at=NOW, lines=tuple(lines))
        self._exc = exc

    def latest(self, *, now=None):
        if self._exc:
            raise self._exc
        return self._snap


class _Chains:
    def __init__(self, by_ticker):
        self._by_ticker = by_ticker
        self.fetched: list[str] = []

    async def get_put_chain(self, ticker, *, min_dte, max_dte):
        self.fetched.append(ticker)
        return self._by_ticker.get(ticker)


class _Book:
    def __init__(self, book):
        self._book = book

    async def current_book(self):
        return self._book


class _Broker:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    async def sell_put(self, intent, *, client_order_id):
        self.calls.append((intent.occ_symbol, client_order_id))
        return OrderResult(client_order_id=client_order_id, accepted=True, broker_order_id="ord-1")


class _Ledger:
    def __init__(self):
        self.records: list[dict] = []
        self.closes: list = []

    def record_open(self, *, run_id, intent, dry_run, result):
        self.records.append({"ticker": intent.ticker, "dry_run": dry_run, "result": result})

    def record_close(self, trade):
        self.closes.append(trade)


def _put(delta=-0.25, bid_cents=120):
    return OptionQuote(
        occ_symbol="AAPL260803P00092000",
        expiry=EXPIRY,
        strike_cents=9200,
        bid_cents=bid_cents,
        iv=0.30,
        delta=delta,
    )


def _chain():
    return ChainData(underlying="AAPL", spot_cents=10000, puts=(_put(),))


def _make(conviction, chains, broker, book, ledger):
    return FestinaCSPExecutor(
        conviction=conviction,
        chains=chains,
        broker=broker,
        book=book,
        ledger=ledger,
        clock=_FixedClock(),
    )


@pytest.mark.anyio
async def test_live_places_one_order_and_records():
    broker, ledger = _Broker(), _Ledger()
    ex = _make(
        _Conviction([Conviction("AAPL", "HOLD", 0.8)]),
        _Chains({"AAPL": _chain()}),
        broker,
        _Book(BookState()),
        ledger,
    )
    res = await ex.run_once(dry_run=False)
    assert isinstance(res, ExecResult)
    assert res.n_orders == 1 and res.n_placed == 1
    assert len(broker.calls) == 1
    assert ledger.records[0]["dry_run"] is False
    assert not res.degenerate


@pytest.mark.anyio
async def test_dry_run_places_nothing_but_records():
    broker, ledger = _Broker(), _Ledger()
    ex = _make(
        _Conviction([Conviction("AAPL", "HOLD", 0.8)]),
        _Chains({"AAPL": _chain()}),
        broker,
        _Book(BookState()),
        ledger,
    )
    res = await ex.run_once(dry_run=True)
    assert res.n_orders == 1 and res.n_placed == 0
    assert broker.calls == []  # NO order placed
    assert ledger.records[0]["dry_run"] is True


@pytest.mark.anyio
async def test_degenerate_flag_when_eligible_but_no_orders():
    # Conviction name but no chain → 0 orders → degenerate=True (loud)
    broker, ledger = _Broker(), _Ledger()
    ex = _make(
        _Conviction([Conviction("AAPL", "HOLD", 0.8)]),
        _Chains({}),  # no chain for AAPL
        broker,
        _Book(BookState()),
        ledger,
    )
    res = await ex.run_once(dry_run=False)
    assert res.n_orders == 0
    assert res.degenerate is True
    assert any("chain" in reason for _t, reason in res.rejections)


@pytest.mark.anyio
async def test_already_open_name_not_fetched_or_sold():
    chains = _Chains({"AAPL": _chain()})
    book = BookState(active_tickers=frozenset({"AAPL"}), active_sectors=("Tech",))
    ex = _make(
        _Conviction([Conviction("AAPL", "HOLD", 0.8)]), chains, _Broker(), _Book(book), _Ledger()
    )
    res = await ex.run_once(dry_run=False)
    assert chains.fetched == []  # eligible filter skips the open name
    assert res.n_orders == 0


@pytest.mark.anyio
async def test_stale_conviction_propagates():
    ex = _make(
        _Conviction([], exc=StaleConvictionError("stale")),
        _Chains({}),
        _Broker(),
        _Book(BookState()),
        _Ledger(),
    )
    with pytest.raises(StaleConvictionError):
        await ex.run_once(dry_run=False)


class _Spot:
    def __init__(self, by_ticker):
        self._by = by_ticker

    async def get_spot_cents(self, ticker):
        return self._by[ticker]


@pytest.mark.anyio
async def test_settle_expired_records_closes():
    from sibyl.execution.csp_executor.settlement import OpenLot

    ledger = _Ledger()
    expired = OpenLot(
        ticker="AAPL",
        festina_run_id=90,
        occ_symbol="AAPL260601P00090000",
        strike_cents=9000,
        quantity=1,
        premium_cents=12000,
        expiry=date(2026, 6, 1),
    )
    fresh = OpenLot(
        ticker="MSFT",
        festina_run_id=90,
        occ_symbol="MSFT261231P00090000",
        strike_cents=9000,
        quantity=1,
        premium_cents=12000,
        expiry=date(2026, 12, 31),
    )
    ex = FestinaCSPExecutor(
        conviction=_Conviction([]),
        chains=_Chains({}),
        broker=_Broker(),
        book=_Book(BookState()),
        ledger=ledger,
        clock=_FixedClock(),
        spot=_Spot({"AAPL": 9500}),
        lot_source=lambda: [expired, fresh],
    )
    closed = await ex.settle_expired()
    assert len(closed) == 1 and closed[0].ticker == "AAPL"
    assert closed[0].realized_pnl_cents == 12000  # spot 9500 ≥ strike 9000 → worthless
    assert len(ledger.closes) == 1


@pytest.mark.anyio
async def test_settle_expired_noop_without_deps():
    ex = _make(_Conviction([]), _Chains({}), _Broker(), _Book(BookState()), _Ledger())
    assert await ex.settle_expired() == []


def test_client_order_id_is_deterministic():
    from sibyl.execution.csp_executor.core import OrderIntent
    from sibyl.execution.csp_executor.greeks import PositionGreeks

    intent = OrderIntent(
        ticker="AAPL",
        occ_symbol="AAPL260803P00092000",
        strike_cents=9200,
        expiry=EXPIRY,
        quantity=1,
        limit_price_cents=120,
        est_premium_cents=12000,
        greeks=PositionGreeks(1, -1, -1, 1),
    )
    cid = client_order_id(90, intent)
    assert cid == "csp-90-AAPL-20260803-9200"
    assert client_order_id(90, intent) == cid  # stable
