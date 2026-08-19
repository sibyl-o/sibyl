"""Contract tests on CAPTURED Alpaca bodies — the wire, not a memory of it (P2b).

Every body here was recorded from the live paper API by
``scripts/capture_alpaca_fixtures.py`` (P2a). Until these, all ~30k tests
asserted against remembered shapes, and two live incidents came through that
gap (the two-ID bug; the 404-exception-type double miss). A fixture cannot
drift the way a memory does — when the vendor changes, recapture and watch
what reddens.

Also pins two audit findings against source:

* the 207 SHAPE SPLIT: ``_request`` wraps a 207 list into ``{"results":
  [...]}`` while ``cancel_all_orders`` read it as a bare list — so the
  bulk-cancel count was ALWAYS ZERO, and a caller checking "did anything
  cancel?" was told no while everything did;
* the ADAPTER OVERCLAIM: ``AlpacaMarket``'s docstring promises "anything it
  cannot read raises NoUsableQuote", but a vendor outage propagated raw — and
  ``run_session`` codes an uncaught exception as a streak-breaking ``failed``
  instead of the coded green ``quote_unavailable`` the promise implies. The
  guarantee is now implemented, and these tests hold it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "scripts"))

from run_sleeve_producer import AlpacaMarket  # noqa: E402

from sibyl.exchanges.alpaca.client import (  # noqa: E402
    _price_string_to_cents,
    multileg_trade_log_legs,
)
from sibyl.markets.base import ContractNotFoundError, MarketError, Side  # noqa: E402

from .test_client import _make_client, _mock_response  # noqa: E402

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "alpaca"


def _fixture(name: str) -> dict:
    """The captured envelope: {description, status_code, body, ...}."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


def _route(name: str) -> httpx.Response:
    f = _fixture(name)
    return _mock_response(f["status_code"], f["body"])


# --- the mleg order, as the wire actually shapes it ---------------------------


class TestCapturedMlegOrder:
    def test_the_filled_spread_round_trips_the_real_client(self):
        f = _fixture("order_mleg_filled_nested")
        body = f["body"]
        # The three facts the campaign's booking depends on, from the WIRE:
        assert body["order_class"] == "mleg"
        assert float(body["limit_price"]) < 0, "net CREDIT is a negative limit_price"
        assert len(body["legs"]) == 2
        # Per-leg fill prices exist ONLY on this nested fetch — the shape the
        # first live smoke trade proved the submit ack does not carry.
        assert all(leg["filled_avg_price"] is not None for leg in body["legs"])

    def test_leg_prices_convert_to_the_cents_the_ledger_books(self):
        body = _fixture("order_mleg_filled_nested")["body"]
        legs = multileg_trade_log_legs(body)
        # Symbol -> price MAPPING, not sorted values: a regression swapping the
        # two legs' prices would survive a sorted comparison (panel, OpenAI).
        by_symbol = {leg["symbol"]: leg["fill_price_cents"] for leg in legs}
        assert by_symbol == {
            "SPY260918P00749000": 472,  # sold
            "SPY260918P00744000": 401,  # bought
        }

    def test_the_package_credit_converts_to_cents(self):
        body = _fixture("order_mleg_filled_nested")["body"]
        credit = _price_string_to_cents(str(body["limit_price"]).lstrip("-"))
        assert credit == 71


# --- the 404 body behind ContractNotFoundError --------------------------------


class TestCaptured404:
    async def test_the_captured_404_raises_ContractNotFoundError(self):
        """The exception type that was guessed wrong TWICE, now pinned to the
        vendor's actual body (code 40410000) through the real client."""
        client, transport = _make_client()
        transport._responses = {"GET /v2/orders:by_client_order_id": _route("order_lookup_404")}
        with pytest.raises(ContractNotFoundError):
            await client._request(
                "GET",
                "/v2/orders:by_client_order_id",
                params={"client_order_id": "fixture-capture-no-such-order"},
            )

    def test_the_captured_body_carries_the_vendor_code(self):
        body = _fixture("order_lookup_404")["body"]
        assert body["code"] == 40410000
        assert "not found" in body["message"]


# --- positions: magnitude + side, from the wire --------------------------------


class TestCapturedPositions:
    async def test_captured_positions_parse_with_magnitude_and_side(self):
        """The R1 sign convention, held against real data: every quantity is a
        MAGNITUDE, shorts carry Side.SELL — never a signed qty."""
        client, transport = _make_client()
        transport._responses = {"GET /v2/positions": _route("positions")}
        positions = await client.get_positions()
        raw = _fixture("positions")["body"]
        assert len(positions) == len(raw) == 18
        # The wire sends shorts as NEGATIVE qty ("-1") AND side "short" — so
        # magnitude-plus-side is a real conversion, not a formality. Absolute
        # pins from the capture (panel: a self-referential count passes
        # vacuously and follows fixture drift):
        assert all(p.quantity >= 0 for p in positions)
        shorts = {p.contract_id: p.quantity for p in positions if p.side == Side.SELL}
        assert shorts == {
            "AAPL260828P00325000": 1,
            "AAPL260904P00320000": 2,
            # the campaign's own short leg, live at capture time:
            "SPY260918P00749000": 1,
        }, (
            "every wire-side 'short' must parse to Side.SELL with |qty| — a "
            "dropped sign is how the reconciler reported 100-unit phantom drift"
        )


# --- account -------------------------------------------------------------------


class TestCapturedAccount:
    async def test_captured_account_parses_to_integer_cents(self):
        client, transport = _make_client()
        transport._responses = {"GET /v2/account": _route("account")}
        balance = await client.get_balance_cents()
        raw = _fixture("account")["body"]
        assert balance == int(round(float(raw["equity"]) * 100))
        assert isinstance(balance, int)


# --- the 207 shape split ---------------------------------------------------------


class TestBulkCancel207:
    async def test_bulk_cancel_COUNTS_what_it_cancelled(self):
        """_request wraps a 207 list into {"results": [...]}; cancel_all_orders
        read it as a bare list, so `len(data) if isinstance(data, list) else 0`
        was ALWAYS 0 — every bulk cancel reported "nothing cancelled" while
        cancelling everything. A caller gating on the count would retry or
        alarm on a success."""
        client, transport = _make_client()
        transport._responses = {
            "DELETE /v2/orders": _mock_response(
                207,
                [
                    {"id": "ord-1", "status": 200},
                    {"id": "ord-2", "status": 200},
                    {"id": "ord-3", "status": 500},
                ],
            )
        }
        cancelled = await client.cancel_all_orders()
        assert cancelled == 2, (
            "cancelled means SUCCEEDED (status < 300): ord-3's 500 is an order "
            "still on the book, and counting it is the misreport that leaves a "
            "caller believing the account is flat"
        )

    async def test_bulk_cancel_reports_ZERO_when_every_item_failed(self):
        client, transport = _make_client()
        transport._responses = {
            "DELETE /v2/orders": _mock_response(
                207,
                [{"id": "ord-1", "status": 500}, {"id": "ord-2"}],  # no status = failure
            )
        }
        assert await client.cancel_all_orders() == 0


# --- the adapter's NoUsableQuote guarantee ---------------------------------------


class _NotFoundClient:
    """Every read raises ContractNotFoundError — the vendor answering ABSENT."""

    async def get_market_data(self, underlying):
        raise ContractNotFoundError("Not found: /v2/stocks/SPY/trades/latest")

    async def get_options_chain(self, *a, **kw):
        raise ContractNotFoundError("Not found: /v2/options/contracts")

    async def get_options_snapshot(self, symbols):
        raise ContractNotFoundError("Not found: /v1beta1/options/snapshots")


class _OutageClient:
    """Every read raises a bare MarketError — auth/429/5xx territory."""

    async def get_market_data(self, underlying):
        raise MarketError("503 upstream")

    async def get_options_chain(self, *a, **kw):
        raise MarketError("503 upstream")

    async def get_options_snapshot(self, symbols):
        raise MarketError("503 upstream")


class TestAdapterQuoteGuarantee:
    """NARROW translation (panel, 7/7 legs): only ContractNotFoundError — the
    vendor ANSWERING that the data is absent — becomes the coded green
    NoUsableQuote. Every other MarketError (401/422/429/5xx) stays a
    streak-breaking failure: a malformed symbol WE built that 404s/422s
    forever must break the streak loudly, not decline green daily while the
    campaign looks healthy. Green is the code path nobody audits (Kimi)."""

    async def test_a_confirmed_ABSENT_read_is_a_no_quote(self):
        from run_sleeve_producer import NoUsableQuote

        market = AlpacaMarket(_NotFoundClient())
        with pytest.raises(NoUsableQuote):
            await market.spot_cents("SPY")
        with pytest.raises(NoUsableQuote):
            await market.put_chain("SPY", dte_min=25, dte_max=50)
        with pytest.raises(NoUsableQuote):
            await market.quotes(["SPY260918P00745000"])

    async def test_a_vendor_OUTAGE_still_breaks_the_streak(self):
        """A 503/401/429 is NOT the vendor answering "absent" — coding it
        green would let an auth rot or a rate-limit spiral report a healthy
        arm forever."""
        market = AlpacaMarket(_OutageClient())
        with pytest.raises(MarketError):
            await market.spot_cents("SPY")
        with pytest.raises(MarketError):
            await market.put_chain("SPY", dte_min=25, dte_max=50)
        with pytest.raises(MarketError):
            await market.quotes(["SPY260918P00745000"])

    async def test_a_priceless_but_valid_response_is_a_no_quote(self):
        """int(None) crashed into a streak-breaking failed; a valid response
        with no last trade is a no-quote condition (GLM)."""
        from run_sleeve_producer import NoUsableQuote

        class NoTrade:
            async def get_market_data(self, underlying):
                class MD:
                    last_price_cents = None

                return MD()

        market = AlpacaMarket(NoTrade())
        with pytest.raises(NoUsableQuote):
            await market.spot_cents("SPY")

    async def test_a_NON_read_error_still_propagates(self):
        """The guarantee covers reads the vendor failed, not bugs in our code:
        a TypeError inside the adapter must stay a loud failure, or the coded
        decline becomes a rug for defects."""

        class Buggy:
            async def get_market_data(self, underlying):
                raise TypeError("our bug, not their outage")

        market = AlpacaMarket(Buggy())
        with pytest.raises(TypeError):
            await market.spot_cents("SPY")


pytestmark = pytest.mark.anyio


def test_fixture_provenance_headers_are_present():
    """Every fixture must say where it came from and how to recapture — a
    fixture without provenance decays into another remembered body."""
    for name in ("order_mleg_filled_nested", "order_lookup_404", "positions", "account"):
        f = _fixture(name)
        assert "capture_alpaca_fixtures" in f["description"]
        assert f["captured_at"]
        assert "endpoint" in f and "status_code" in f
