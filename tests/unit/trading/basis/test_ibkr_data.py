"""tests/unit/trading/basis/test_ibkr_data.py — IBKR delayed-quote adapter unit tests.

All tests use an injected fake IB object (duck-typed); ib_async is never
imported here.  settle_seconds=0 to skip the real asyncio.sleep delay.

Test matrix
-----------
(a) Two roots × expiries enumerated; nearest max_expiries_per_root quoted;
    result sorted by (root, expiry_yyyymmdd).
(b) Quote with NaN bid is dropped; quote with NaN ask is dropped;
    NaN close is kept (close is load-bearing for MTM but not for entry).
(c) reqMarketDataType(3) is called before any reqMktData (verified via call log).
(d) quote_ts is tz-aware UTC.
(e) cancelMktData is called for every contract that had reqMktData called, even
    when one ticker raises on attribute access (injected RaisingTicker).
(f) Injected-ib path performs no connect/disconnect.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field

import pytest

from sibyl.trading.basis.ibkr_data import RawFuturesQuote, fetch_quotes

# ---------------------------------------------------------------------------
# Fake ib_async surface (duck-typed; no ib_async import here)
# ---------------------------------------------------------------------------


@dataclass
class _FakeContract:
    symbol: str
    lastTradeDateOrContractMonth: str
    exchange: str = "CME"
    currency: str = "USD"


@dataclass
class _FakeContractDetail:
    contract: _FakeContract


@dataclass
class _FakeTicker:
    bid: float
    ask: float
    close: float
    futuresOpenInterest: float = field(default_factory=lambda: float("nan"))


class _RaisingTicker:
    """Ticker whose .bid property raises RuntimeError (simulates feed failure)."""

    @property
    def bid(self) -> float:
        raise RuntimeError("simulated ticker failure: no delayed data")

    ask: float = 100.0
    close: float = 99.0
    futuresOpenInterest: float = float("nan")


class _FakeIB:
    """Duck-typed IB replacement that records every method call in order."""

    def __init__(
        self,
        details_by_root: dict[str, list[_FakeContractDetail]],
        tickers_by_expiry: dict[str, object],
    ) -> None:
        self._details = details_by_root
        self._tickers = tickers_by_expiry
        # Ordered call log: list of (method_name, argument)
        self.call_log: list[tuple[str, object]] = []
        self.cancel_calls: list[str] = []
        self.mkt_data_type_calls: list[int] = []
        self.connect_calls: int = 0
        self.disconnect_calls: int = 0

    async def reqContractDetailsAsync(self, contract: object) -> list[_FakeContractDetail]:
        root = getattr(contract, "symbol", "")
        return self._details.get(root, [])

    async def qualifyContractsAsync(self, contracts: list[object]) -> list[object]:
        # No-op: contracts from reqContractDetailsAsync are already qualified.
        return contracts

    def reqMarketDataType(self, market_data_type: int) -> None:
        self.call_log.append(("reqMarketDataType", market_data_type))
        self.mkt_data_type_calls.append(market_data_type)

    def reqMktData(
        self,
        contract: object,
        generic_tick_list: str,
        snapshot: bool,
        regulatory_snapshot: bool,
    ) -> object:
        expiry = getattr(contract, "lastTradeDateOrContractMonth", "")
        self.call_log.append(("reqMktData", expiry))
        return self._tickers[expiry]

    def cancelMktData(self, contract: object) -> None:
        expiry = getattr(contract, "lastTradeDateOrContractMonth", "")
        self.call_log.append(("cancelMktData", expiry))
        self.cancel_calls.append(expiry)

    async def connectAsync(self, host: str, port: int, clientId: int, timeout: float) -> None:
        self.connect_calls += 1

    def disconnect(self) -> None:
        self.disconnect_calls += 1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


def _make_details(root: str, expiries: list[str]) -> list[_FakeContractDetail]:
    return [
        _FakeContractDetail(contract=_FakeContract(symbol=root, lastTradeDateOrContractMonth=e))
        for e in expiries
    ]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestFetchQuotes:
    """Task-7: IBKR delayed-quote adapter correctness."""

    # (a) Two roots × expiries —————————————————————————————————————————————

    def test_two_roots_nearest_expiries_sorted(self) -> None:
        """(a) Two roots, 5+3 expiries; nearest max_expiries_per_root kept; sorted."""
        mbt_expiries = [
            "20260919",
            "20261017",
            "20261219",
            "20270317",
            "20270617",
        ]
        met_expiries = ["20260919", "20261017", "20261219"]

        details: dict[str, list[_FakeContractDetail]] = {
            "MBT": _make_details("MBT", mbt_expiries),
            "MET": _make_details("MET", met_expiries),
        }
        tickers: dict[str, object] = {
            e: _FakeTicker(bid=60000.0 + i, ask=60001.0 + i, close=59999.0 + i)
            for i, e in enumerate(mbt_expiries + met_expiries)
        }

        fake_ib = _FakeIB(details, tickers)
        quotes = _run(fetch_quotes(["MBT", "MET"], ib=fake_ib, settle_seconds=0))

        mbt_quotes = [q for q in quotes if q.root == "MBT"]
        met_quotes = [q for q in quotes if q.root == "MET"]

        # MBT capped at max_expiries_per_root=4; MET has only 3 → all returned.
        assert len(mbt_quotes) == 4, f"expected 4 MBT quotes, got {len(mbt_quotes)}"
        assert len(met_quotes) == 3, f"expected 3 MET quotes, got {len(met_quotes)}"

        # Nearest 4 MBT expiries (sorted ascending from the 5 available).
        assert [q.expiry_yyyymmdd for q in mbt_quotes] == mbt_expiries[:4]
        assert [q.expiry_yyyymmdd for q in met_quotes] == met_expiries

        # Overall result sorted by (root, expiry).
        assert quotes == sorted(quotes, key=lambda q: (q.root, q.expiry_yyyymmdd))

    # (b) NaN handling —————————————————————————————————————————————————————

    def test_nan_bid_quote_dropped(self) -> None:
        """(b) A NaN-bid expiry is dropped; sibling valid expiries are kept."""
        expiries = ["20260919", "20261017", "20261219"]
        details = {"MBT": _make_details("MBT", expiries)}
        tickers: dict[str, object] = {
            "20260919": _FakeTicker(bid=float("nan"), ask=60001.0, close=59999.0),
            "20261017": _FakeTicker(bid=60100.0, ask=60101.0, close=60050.0),
            "20261219": _FakeTicker(bid=60200.0, ask=60201.0, close=60150.0),
        }

        fake_ib = _FakeIB(details, tickers)
        quotes = _run(fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0))

        assert len(quotes) == 2
        assert not any(q.expiry_yyyymmdd == "20260919" for q in quotes)

    def test_nan_ask_quote_dropped(self) -> None:
        """(b) A NaN-ask expiry is also dropped."""
        expiries = ["20260919"]
        details = {"MBT": _make_details("MBT", expiries)}
        tickers: dict[str, object] = {
            "20260919": _FakeTicker(bid=60000.0, ask=float("nan"), close=59999.0)
        }

        fake_ib = _FakeIB(details, tickers)
        quotes = _run(fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0))

        assert len(quotes) == 0

    def test_nan_close_kept(self) -> None:
        """(b) NaN close is kept — bid/ask are entry-critical; MTM handled upstream."""
        expiries = ["20260919"]
        details = {"MBT": _make_details("MBT", expiries)}
        tickers: dict[str, object] = {
            "20260919": _FakeTicker(bid=60000.0, ask=60001.0, close=float("nan"))
        }

        fake_ib = _FakeIB(details, tickers)
        quotes = _run(fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0))

        assert len(quotes) == 1
        assert math.isnan(quotes[0].close)

    # (c) reqMarketDataType ordering ————————————————————————————————————————

    def test_req_market_data_type_3_before_req_mkt_data(self) -> None:
        """(c) reqMarketDataType(3) appears before any reqMktData in the call log."""
        expiries = ["20260919", "20261017"]
        details = {"MBT": _make_details("MBT", expiries)}
        tickers: dict[str, object] = {
            e: _FakeTicker(bid=60000.0, ask=60001.0, close=59999.0) for e in expiries
        }

        fake_ib = _FakeIB(details, tickers)
        _run(fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0))

        names = [name for name, _ in fake_ib.call_log]

        assert "reqMarketDataType" in names, "reqMarketDataType was never called"
        assert "reqMktData" in names, "reqMktData was never called"

        idx_type = next(i for i, n in enumerate(names) if n == "reqMarketDataType")
        idx_first_mkt = next(i for i, n in enumerate(names) if n == "reqMktData")
        assert idx_type < idx_first_mkt, (
            f"reqMarketDataType at index {idx_type} must precede "
            f"first reqMktData at index {idx_first_mkt}"
        )

        # Specifically called with market data type 3 (delayed).
        assert fake_ib.mkt_data_type_calls == [3]

    # (d) quote_ts timezone ————————————————————————————————————————————————

    def test_quote_ts_tz_aware_utc(self) -> None:
        """(d) quote_ts is tz-aware UTC on every returned quote."""

        expiries = ["20260919"]
        details = {"MBT": _make_details("MBT", expiries)}
        tickers: dict[str, object] = {
            "20260919": _FakeTicker(bid=60000.0, ask=60001.0, close=59999.0)
        }

        fake_ib = _FakeIB(details, tickers)
        quotes = _run(fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0))

        assert len(quotes) == 1
        ts = quotes[0].quote_ts
        assert ts.tzinfo is not None, "quote_ts must be tz-aware"
        assert ts.utcoffset().total_seconds() == 0, "quote_ts must be UTC (offset=0)"

    # (e) cancelMktData cleanup —————————————————————————————————————————————

    def test_cancel_mkt_data_called_for_all_even_when_ticker_raises(self) -> None:
        """(e) cancelMktData called for every contract even when one ticker raises."""
        expiries = ["20260919", "20261017"]
        details = {"MBT": _make_details("MBT", expiries)}
        tickers: dict[str, object] = {
            "20260919": _RaisingTicker(),  # raises on .bid access
            "20261017": _FakeTicker(bid=60100.0, ask=60101.0, close=60050.0),
        }

        fake_ib = _FakeIB(details, tickers)
        quotes = _run(fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0))

        # cancelMktData must be called for BOTH contracts regardless of the raise.
        assert set(fake_ib.cancel_calls) == {
            "20260919",
            "20261017",
        }, f"expected both expiries cancelled, got {fake_ib.cancel_calls}"

        # The raising ticker's quote is absent; the healthy one is present.
        assert not any(q.expiry_yyyymmdd == "20260919" for q in quotes)
        assert any(q.expiry_yyyymmdd == "20261017" for q in quotes)

    # (f) no connect/disconnect when ib is injected ————————————————————————

    def test_injected_ib_no_connect_disconnect(self) -> None:
        """(f) Injected-ib path skips connect and disconnect."""
        expiries = ["20260919"]
        details = {"MBT": _make_details("MBT", expiries)}
        tickers: dict[str, object] = {
            "20260919": _FakeTicker(bid=60000.0, ask=60001.0, close=59999.0)
        }

        fake_ib = _FakeIB(details, tickers)
        _run(fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0))

        assert fake_ib.connect_calls == 0, "connect must not be called on injected ib"
        assert fake_ib.disconnect_calls == 0, "disconnect must not be called on injected ib"

    # Additional correctness checks ————————————————————————————————————————

    def test_open_interest_none_when_nan(self) -> None:
        """open_interest is None when the delayed feed returns NaN."""
        expiries = ["20260919"]
        details = {"MBT": _make_details("MBT", expiries)}
        tickers: dict[str, object] = {
            "20260919": _FakeTicker(
                bid=60000.0, ask=60001.0, close=59999.0, futuresOpenInterest=float("nan")
            )
        }

        fake_ib = _FakeIB(details, tickers)
        quotes = _run(fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0))

        assert len(quotes) == 1
        assert quotes[0].open_interest is None

    def test_open_interest_float_when_available(self) -> None:
        """open_interest is a float when the delayed feed provides a value."""
        expiries = ["20260919"]
        details = {"MBT": _make_details("MBT", expiries)}
        tickers: dict[str, object] = {
            "20260919": _FakeTicker(
                bid=60000.0, ask=60001.0, close=59999.0, futuresOpenInterest=15000.0
            )
        }

        fake_ib = _FakeIB(details, tickers)
        quotes = _run(fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0))

        assert len(quotes) == 1
        assert quotes[0].open_interest == 15000.0

    def test_empty_root_returns_no_quotes(self) -> None:
        """Root with no contract details returns an empty list (no crash)."""
        fake_ib = _FakeIB(details_by_root={}, tickers_by_expiry={})
        quotes = _run(fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0))
        assert quotes == []

    def test_raw_futures_quote_is_frozen_dataclass(self) -> None:
        """RawFuturesQuote is a frozen dataclass (immutable)."""
        from datetime import UTC as _UTC

        q = RawFuturesQuote(
            root="MBT",
            expiry_yyyymmdd="20260919",
            bid=60000.0,
            ask=60001.0,
            close=59999.0,
            open_interest=None,
            quote_ts=__import__("datetime").datetime.now(_UTC),
        )
        with pytest.raises((AttributeError, TypeError)):
            q.bid = 99.0  # type: ignore[misc]
