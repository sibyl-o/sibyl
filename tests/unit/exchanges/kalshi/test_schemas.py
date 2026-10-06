"""Tests for Kalshi API response → internal dataclass conversion.

Every payload here is in the venue's CURRENT shape (#2473): prices only as ``*_dollars``
strings and counts only as ``*_fp`` strings, the integer fields having been removed from
all REST and WS payloads on 2026-03-12. Market records follow the venue bytes in
``tests/fixtures/kalshi/venue_20261002T211721Z/``; orders, fills and positions are
SPEC-SHAPED (openapi.yaml required fields), since the account has no activity to capture.
The fixed-point policies themselves are pinned in ``test_fixed_point.py``.
"""

from __future__ import annotations

from typing import Any

from sibyl.exchanges.kalshi.schemas import (
    build_batch_cancel_body,
    build_batch_create_body,
    build_create_order_body,
    parse_contract,
    parse_fill,
    parse_market_data,
    parse_market_listing,
    parse_order,
    parse_orderbook,
    parse_position,
    parse_ticker_message,
)
from sibyl.markets.base import OrderStatus, Side


def _d(cents: int) -> str:
    """Whole cents as the venue's 4-dp dollar string."""
    return f"{cents / 100:.4f}"


def _market(ticker: str = "KXNFL-26-WIN-KC", **over: Any) -> dict[str, Any]:
    """A market record with every field the spec requires, in the venue's encodings."""
    m: dict[str, Any] = {
        "ticker": ticker,
        "event_ticker": ticker.rsplit("-", 1)[0],
        "title": "",
        "status": "active",
        "market_type": "binary",
        "last_price_dollars": _d(55),
        "yes_bid_dollars": _d(54),
        "yes_ask_dollars": _d(56),
        "yes_bid_size_fp": "10.00",
        "yes_ask_size_fp": "12.00",
        "volume_fp": "5000.00",
        "volume_24h_fp": "1000.00",
        "open_interest_fp": "2000.00",
    }
    m.update(over)
    return m


def _order(**over: Any) -> dict[str, Any]:
    """A spec-shaped Order (openapi.yaml required fields)."""
    o: dict[str, Any] = {
        "order_id": "exchange-123",
        "user_id": "u-1",
        "client_order_id": "my-order-1",
        "ticker": "KXNFL-26-SPREAD-KC-BUF-3.5",
        "outcome_side": "yes",
        "book_side": "bid",
        "type": "limit",
        "status": "resting",
        "yes_price_dollars": _d(55),
        "no_price_dollars": _d(45),
        "initial_count_fp": "10.00",
        "fill_count_fp": "0.00",
        "remaining_count_fp": "10.00",
        "taker_fill_cost_dollars": "0.0000",
        "maker_fill_cost_dollars": "0.0000",
        "taker_fees_dollars": "0.0000",
        "maker_fees_dollars": "0.0000",
        "created_time": "2024-01-01T00:00:00Z",
        "last_update_time": "2024-01-01T00:00:00Z",
    }
    o.update(over)
    return o


def _fill(**over: Any) -> dict[str, Any]:
    """A spec-shaped REST Fill (openapi.yaml required fields)."""
    f: dict[str, Any] = {
        "fill_id": "fill-abc",
        "trade_id": "trade-123",
        "exchange_index": 0,
        "order_id": "order-456",
        "ticker": "KXNFL-26-WIN-KC",
        "market_ticker": "KXNFL-26-WIN-KC",
        "outcome_side": "yes",
        "book_side": "bid",
        "count_fp": "5.00",
        "yes_price_dollars": _d(55),
        "no_price_dollars": _d(45),
        "is_taker": True,
        "fee_cost": "0.100000",
        "created_time": "2024-01-01T10:00:00Z",
    }
    f.update(over)
    return f


def _position(ticker: str, position_fp: str, exposure: str) -> dict[str, Any]:
    """A spec-shaped MarketPosition (openapi.yaml required fields)."""
    return {
        "ticker": ticker,
        "exchange_index": 0,
        "total_traded_dollars": exposure,
        "position_fp": position_fp,
        "market_exposure_dollars": exposure,
        "realized_pnl_dollars": "0.0000",
        "fees_paid_dollars": "0.0000",
        "last_updated_ts": "2024-01-01T00:00:00Z",
    }


# ============================================================
# Order parsing
# ============================================================


class TestParseOrder:
    """Convert Kalshi order JSON to our Order dataclass."""

    def test_resting_order(self):
        """Resting order maps to OPEN status."""
        order = parse_order(_order())

        assert order.order_id == "my-order-1"  # Uses client_order_id
        assert order.exchange_order_id == "exchange-123"
        assert order.contract_id == "KXNFL-26-SPREAD-KC-BUF-3.5"
        assert order.side == Side.YES
        assert order.price_cents == 55
        assert order.quantity == 10
        assert order.filled_quantity == 0
        assert order.status == OrderStatus.OPEN

    def test_executed_order(self):
        """Executed order maps to FILLED status."""
        order = parse_order(
            _order(
                status="executed",
                yes_price_dollars=_d(60),
                initial_count_fp="5.00",
                fill_count_fp="5.00",
                remaining_count_fp="0.00",
                taker_fill_cost_dollars="2.7500",
                maker_fill_cost_dollars="0.2500",
            )
        )

        assert order.status == OrderStatus.FILLED
        assert order.filled_quantity == 5
        assert order.avg_fill_price_cents == 60  # ($2.75 + $0.25) / 5

    def test_canceled_order(self):
        """Canceled order maps to CANCELLED status."""
        order = parse_order(
            _order(
                outcome_side="no",
                book_side="ask",
                status="canceled",
                no_price_dollars=_d(42),
                yes_price_dollars=_d(58),
                initial_count_fp="20.00",
            )
        )

        assert order.status == OrderStatus.CANCELLED
        assert order.side == Side.NO
        assert order.price_cents == 42

    def test_partially_filled_resting(self):
        """Resting order with fills maps to PARTIAL."""
        order = parse_order(
            _order(
                yes_price_dollars=_d(50),
                fill_count_fp="3.00",
                remaining_count_fp="7.00",
                taker_fill_cost_dollars="1.5000",
            )
        )

        assert order.status == OrderStatus.PARTIAL
        assert order.filled_quantity == 3
        assert order.quantity == 10

    def test_no_client_order_id_uses_exchange_id(self):
        """When no client_order_id, use exchange order_id."""
        order = parse_order(_order(order_id="exchange-only", client_order_id=""))
        assert order.order_id == "exchange-only"


# ============================================================
# Fill parsing
# ============================================================


class TestParseFill:
    """Convert Kalshi fill JSON to our Fill dataclass."""

    def test_basic_fill(self):
        """Standard fill with all fields."""
        fill = parse_fill(_fill())

        assert fill.fill_id == "fill-abc"
        assert fill.order_id == "order-456"
        assert fill.contract_id == "KXNFL-26-WIN-KC"
        assert fill.side == Side.YES
        assert fill.price_cents == 55
        assert fill.quantity == 5
        assert fill.fee_cents == 10

    def test_no_side_fill(self):
        """NO fill uses no_price_dollars."""
        fill = parse_fill(
            _fill(
                outcome_side="no",
                book_side="ask",
                count_fp="3.00",
                yes_price_dollars=_d(60),
                no_price_dollars=_d(40),
            )
        )

        assert fill.side == Side.NO
        assert fill.price_cents == 40
        assert fill.quantity == 3

    def test_fee_as_dollar_string(self):
        """fee_cost (fixed-point dollars) is converted to cents."""
        assert parse_fill(_fill(fee_cost="0.150000")).fee_cents == 15

    def test_missing_fill_id_uses_trade_id(self):
        """Falls back to trade_id if fill_id not present."""
        data = _fill(trade_id="trade-only")
        del data["fill_id"]
        assert parse_fill(data).fill_id == "trade-only"


# ============================================================
# Position parsing
# ============================================================


class TestParsePosition:
    """Convert Kalshi position JSON to our Position dataclass."""

    def test_positive_position_is_yes(self):
        """Positive position_fp = YES side."""
        pos = parse_position(_position("KXNFL-26-WIN-KC", "10.00", "5.5000"))

        assert pos.contract_id == "KXNFL-26-WIN-KC"
        assert pos.side == Side.YES
        assert pos.quantity == 10
        assert pos.avg_entry_cents == 55  # $5.50 / 10

    def test_negative_position_is_no(self):
        """Negative position_fp = NO side."""
        pos = parse_position(_position("KXNFL-26-SPREAD-KC-BUF-3.5", "-5.00", "2.2500"))

        assert pos.side == Side.NO
        assert pos.quantity == 5
        assert pos.avg_entry_cents == 45  # $2.25 / 5

    def test_zero_position(self):
        """Zero position = no holdings."""
        pos = parse_position(_position("KXNFL-26-WIN-BUF", "0.00", "0.0000"))
        assert pos.quantity == 0


# ============================================================
# OrderBook parsing
# ============================================================


class TestParseOrderbook:
    """Convert Kalshi orderbook JSON to our OrderBook."""

    def test_basic_orderbook(self):
        """Standard 2-level orderbook (levels ascending, as the venue sends them)."""
        data = {
            "orderbook_fp": {
                "yes_dollars": [[_d(50), "100.00"], [_d(55), "200.00"]],
                "no_dollars": [[_d(45), "150.00"], [_d(50), "300.00"]],
            }
        }
        ob = parse_orderbook(data, "TEST-01")

        assert ob.contract_id == "TEST-01"
        # YES bids sorted descending (55 first, then 50)
        assert len(ob.yes_bids) == 2
        assert ob.yes_bids[0].price_cents == 55
        assert ob.yes_bids[0].quantity == 200
        assert ob.yes_bids[1].price_cents == 50
        assert ob.yes_bids[1].quantity == 100

        # YES asks = 100 - NO bids (55 from no@45, 50 from no@50)
        assert len(ob.yes_asks) == 2
        # Sorted ascending: 50 first, then 55
        assert ob.yes_asks[0].price_cents == 50
        assert ob.yes_asks[1].price_cents == 55

    def test_empty_orderbook(self):
        """Empty orderbook has no levels."""
        ob = parse_orderbook({"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}, "TEST-01")

        assert len(ob.yes_bids) == 0
        assert len(ob.yes_asks) == 0
        assert ob.mid_price_cents is None

    def test_one_sided_book(self):
        """Only yes bids, no asks."""
        data = {"orderbook_fp": {"yes_dollars": [[_d(50), "100.00"]], "no_dollars": []}}
        ob = parse_orderbook(data, "TEST-01")

        assert len(ob.yes_bids) == 1
        assert len(ob.yes_asks) == 0


# ============================================================
# Market data parsing
# ============================================================


class TestParseMarketData:
    """Convert Kalshi market JSON to MarketData."""

    def test_basic_market(self):
        """Standard market with all fields."""
        md = parse_market_data(_market())

        assert md.contract_id == "KXNFL-26-WIN-KC"
        assert md.last_price_cents == 55
        assert md.yes_bid_cents == 54
        assert md.yes_ask_cents == 56
        assert md.volume_24h == 1000  # volume_24h_fp, not the total volume_fp
        assert md.open_interest == 2000

    def test_float_low_cents_read_exactly(self):
        """The dollar strings convert exactly (int(float(x) * 100) read 0.29 as 28)."""
        md = parse_market_data(
            _market(last_price_dollars=_d(29), yes_bid_dollars=_d(57), yes_ask_dollars=_d(58))
        )

        assert (md.last_price_cents, md.yes_bid_cents, md.yes_ask_cents) == (29, 57, 58)

    def test_ticker_message_parsing(self):
        """Parse a WebSocket ticker msg (price_dollars, total volume_fp)."""
        msg = {
            "market_ticker": "KXNFL-26-SPREAD-KC-BUF-3.5",
            "yes_bid_dollars": _d(50),
            "yes_ask_dollars": _d(53),
            "price_dollars": _d(51),
            "volume_fp": "500.00",
            "open_interest_fp": "200.00",
        }
        md = parse_ticker_message(msg)

        assert md.contract_id == "KXNFL-26-SPREAD-KC-BUF-3.5"
        assert md.last_price_cents == 51
        assert md.yes_bid_cents == 50
        assert md.yes_ask_cents == 53
        assert (md.volume_24h, md.open_interest) == (500, 200)


# ============================================================
# Contract parsing
# ============================================================


class TestParseContract:
    """Convert Kalshi market JSON to Contract."""

    def test_active_nfl_contract(self):
        """Active NFL contract."""
        contract = parse_contract(
            _market("KXNFL-26-WIN-KC", event_ticker="KXNFL-26", title="Kansas City Chiefs to win")
        )

        assert contract.contract_id == "KXNFL-26-WIN-KC"
        assert contract.event_id == "KXNFL-26"
        assert contract.title == "Kansas City Chiefs to win"
        assert contract.is_active is True
        assert contract.last_price_cents == 55
        assert (contract.volume, contract.open_interest) == (5000, 2000)

    def test_closed_contract(self):
        """Closed/determined contract."""
        contract = parse_contract(
            _market("KXNFL-25-WIN-SEA", status="determined", last_price_dollars="1.0000")
        )
        assert contract.is_active is False

    def test_between_bracket_geometry_extracted(self):
        """Scalar-bracket 'between' market carries floor/cap/strike_type."""
        contract = parse_contract(
            _market(
                "KXETH-26JUN0213-B2080",
                title="Ethereum price at Jun 2, 2026 at 1pm EDT?",
                market_type="scalar",
                strike_type="between",
                floor_strike=2070,
                cap_strike=2089.99,
            )
        )
        assert contract.strike_type == "between"
        assert contract.floor_strike == 2070.0
        assert contract.cap_strike == 2089.99
        assert contract.result is None

    def test_greater_tail_open_top(self):
        """'greater' tail has floor only, cap None."""
        contract = parse_contract(
            _market("KXBTC-26JUN0213-T81799.99", strike_type="greater", floor_strike=81799.99)
        )
        assert contract.strike_type == "greater"
        assert contract.floor_strike == 81799.99
        assert contract.cap_strike is None

    def test_less_tail_open_bottom(self):
        """'less' tail has cap only, floor None."""
        contract = parse_contract(
            _market("KXETH-26JUN0213-T1230", strike_type="less", cap_strike=1230)
        )
        assert contract.strike_type == "less"
        assert contract.floor_strike is None
        assert contract.cap_strike == 1230.0

    def test_finalized_result_extracted(self):
        """A finalized market exposes its authoritative result."""
        contract = parse_contract(
            _market(
                "KXETH-26MAY2917-B2080",
                strike_type="between",
                floor_strike=2060,
                cap_strike=2099.99,
                status="finalized",
                result="no",
            )
        )
        assert contract.result == "no"
        assert contract.is_active is False

    def test_threshold_contract_has_no_bracket_fields(self):
        """A plain binary (NFL) parses with None bracket geometry (no regression)."""
        contract = parse_contract(_market("KXNFL-26-WIN-KC"))
        assert contract.strike_type is None
        assert contract.floor_strike is None
        assert contract.cap_strike is None


class TestParseMarketListing:
    """Lightweight scan dict must surface scalar-bracket geometry."""

    def test_between_bracket_fields_present(self):
        listing = parse_market_listing(
            _market(
                "KXBTC-26JUN0213-B67950",
                title="Bitcoin price?",
                market_type="scalar",
                strike_type="between",
                floor_strike=67900,
                cap_strike=67999.99,
                yes_bid_dollars=_d(10),
                yes_ask_dollars=_d(12),
            )
        )
        assert listing["strike_type"] == "between"
        assert listing["floor_strike"] == 67900.0
        assert listing["cap_strike"] == 67999.99
        assert listing["yes_bid"] == 10

    def test_tails_carry_single_bound(self):
        greater = parse_market_listing(
            _market("KXBTC-X-T100000", strike_type="greater", floor_strike=100000)
        )
        assert greater["strike_type"] == "greater"
        assert greater["floor_strike"] == 100000.0
        assert greater["cap_strike"] is None

        less = parse_market_listing(_market("KXBTC-X-T50000", strike_type="less", cap_strike=50000))
        assert less["strike_type"] == "less"
        assert less["floor_strike"] is None
        assert less["cap_strike"] == 50000.0

    def test_non_bracket_listing_has_none_geometry(self):
        listing = parse_market_listing(_market("KXNHLGAME-X-TOR"))
        assert listing["strike_type"] is None
        assert listing["floor_strike"] is None
        assert listing["cap_strike"] is None


# ============================================================
# Request body builders
# ============================================================


class TestRequestBodyBuilders:
    """Build Kalshi API request bodies from our dataclasses."""

    def test_create_order_yes(self):
        """YES buy order body."""
        from sibyl.markets.base import Order, Side

        order = Order(
            order_id="my-order-1",
            contract_id="KXNFL-26-WIN-KC",
            side=Side.YES,
            price_cents=55,
            quantity=10,
        )
        body = build_create_order_body(order)

        assert body["ticker"] == "KXNFL-26-WIN-KC"
        assert body["side"] == "yes"
        assert body["action"] == "buy"
        assert body["count"] == 10
        assert body["yes_price"] == 55
        assert body["client_order_id"] == "my-order-1"
        assert "no_price" not in body

    def test_create_order_no(self):
        """NO buy order body."""
        from sibyl.markets.base import Order, Side

        order = Order(
            order_id="my-order-2",
            contract_id="KXNFL-26-SPREAD-KC-BUF-3.5",
            side=Side.NO,
            price_cents=42,
            quantity=5,
        )
        body = build_create_order_body(order)

        assert body["side"] == "no"
        assert body["no_price"] == 42
        assert "yes_price" not in body

    def test_batch_create_body(self):
        """Batch create includes all orders."""
        from sibyl.markets.base import Order, Side

        orders = [
            Order(
                order_id=f"o-{i}",
                contract_id=f"C-{i}",
                side=Side.YES,
                price_cents=50,
                quantity=1,
            )
            for i in range(3)
        ]
        body = build_batch_create_body(orders)

        assert len(body["orders"]) == 3
        assert body["orders"][0]["ticker"] == "C-0"
        assert body["orders"][2]["client_order_id"] == "o-2"

    def test_batch_cancel_body(self):
        """Batch cancel includes order IDs."""
        body = build_batch_cancel_body(["order-1", "order-2", "order-3"])

        assert len(body["orders"]) == 3
        assert body["orders"][0]["order_id"] == "order-1"


# ============================================================
# Bid/ask sizes + settlement passthroughs (P0-3/P0-4)
# ============================================================


def test_parse_market_listing_reads_fp_sizes() -> None:
    d = parse_market_listing(
        _market(
            "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
            yes_bid_dollars="0.0800",
            yes_ask_dollars="0.0900",
            yes_bid_size_fp="37.98",
            yes_ask_size_fp="538.00",
            volume_fp="128.78",
            strike_type="greater",
            floor_strike=349.5,
        )
    )
    assert (d["yes_bid"], d["yes_ask"]) == (8, 9)
    assert (d["yes_bid_size"], d["yes_ask_size"]) == (37, 538)  # fractional sizes floor
    assert d["volume"] == 128
    assert d["floor_strike"] == 349.5


def test_parse_market_listing_absent_sizes_are_none() -> None:
    # The old parser read an absent size as 0, indistinguishable from an empty touch. The
    # listing reads it as None (unknown) and never raises: weather discovery reads only the
    # ticker (#2473, tau's ruling).
    m = _market()
    del m["yes_bid_size_fp"]
    d = parse_market_listing(m)
    assert (d["ticker"], d["yes_bid_size"], d["yes_ask_size"]) == ("KXNFL-26-WIN-KC", None, 12)


def test_parse_market_listing_settlement_passthroughs_round_trip() -> None:
    d = parse_market_listing(
        _market(
            "X",
            event_ticker="E",
            open_time="2026-09-10T17:00:00Z",
            close_time="2026-09-14T20:00:00Z",
            expiration_value="yes",
            settlement_ts=1789999999,
            settlement_value_dollars="1.00",
        )
    )
    assert (
        d["open_time"],
        d["close_time"],
        d["expiration_value"],
        d["settlement_ts"],
        d["settlement_value"],
    ) == ("2026-09-10T17:00:00Z", "2026-09-14T20:00:00Z", "yes", 1789999999, "1.00")
