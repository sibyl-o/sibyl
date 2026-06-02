"""Tests for Public.com schema converters."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

pytest.importorskip("public_api_sdk", reason="public_api_sdk not installed")

from public_api_sdk.models.instrument_type import InstrumentType as SdkInstrumentType
from public_api_sdk.models.order import (
    Order as SdkOrder,
)
from public_api_sdk.models.order import (
    OrderInstrument,
)
from public_api_sdk.models.order import (
    OrderSide as SdkOrderSide,
)
from public_api_sdk.models.order import (
    OrderStatus as SdkOrderStatus,
)
from public_api_sdk.models.order import (
    OrderType as SdkOrderType,
)
from public_api_sdk.models.portfolio import (
    PortfolioPosition,
)
from public_api_sdk.models.quote import Quote as SdkQuote
from public_api_sdk.models.quote import QuoteOutcome

from sibyl.exchanges.public.schemas import (
    _cents_to_decimal,
    _dollars_to_cents,
    _map_status,
    _sdk_side_to_sibyl,
    _side_to_sdk,
    build_order_request,
    sdk_instrument_to_contract,
    sdk_order_to_sibyl,
    sdk_position_to_sibyl,
    sdk_quote_to_market_data,
    sdk_quote_to_orderbook,
)
from sibyl.markets.base import (
    ContractType,
    Order,
    OrderStatus,
    Side,
)

# ============================================================
# Dollar/cents conversion
# ============================================================


class TestDollarsToCents:
    def test_decimal(self):
        assert _dollars_to_cents(Decimal("150.25")) == 15025

    def test_string(self):
        assert _dollars_to_cents("42.99") == 4299

    def test_float(self):
        assert _dollars_to_cents(10.50) == 1050

    def test_int(self):
        assert _dollars_to_cents(100) == 10000

    def test_none(self):
        assert _dollars_to_cents(None) == 0

    def test_zero(self):
        assert _dollars_to_cents(Decimal("0")) == 0

    def test_small_value(self):
        assert _dollars_to_cents(Decimal("0.01")) == 1

    def test_rounding(self):
        # 1.005 rounds up to 1.01 = 101 cents
        assert _dollars_to_cents(Decimal("1.005")) == 101

    def test_invalid(self):
        assert _dollars_to_cents("not-a-number") == 0


class TestCentsToDecimal:
    def test_basic(self):
        assert _cents_to_decimal(15025) == Decimal("150.25")

    def test_zero(self):
        assert _cents_to_decimal(0) == Decimal("0")

    def test_one_cent(self):
        assert _cents_to_decimal(1) == Decimal("0.01")


# ============================================================
# Status mapping
# ============================================================


class TestStatusMapping:
    @pytest.mark.parametrize(
        "sdk_status,expected",
        [
            (SdkOrderStatus.NEW, OrderStatus.PENDING),
            (SdkOrderStatus.PARTIALLY_FILLED, OrderStatus.PARTIAL),
            (SdkOrderStatus.FILLED, OrderStatus.FILLED),
            (SdkOrderStatus.CANCELLED, OrderStatus.CANCELLED),
            (SdkOrderStatus.QUEUED_CANCELLED, OrderStatus.CANCELLED),
            (SdkOrderStatus.REJECTED, OrderStatus.REJECTED),
            (SdkOrderStatus.PENDING_REPLACE, OrderStatus.OPEN),
            (SdkOrderStatus.PENDING_CANCEL, OrderStatus.OPEN),
            (SdkOrderStatus.EXPIRED, OrderStatus.CANCELLED),
            (SdkOrderStatus.REPLACED, OrderStatus.CANCELLED),
            (SdkOrderStatus.UNKNOWN, OrderStatus.PENDING),
        ],
    )
    def test_all_statuses(self, sdk_status, expected):
        assert _map_status(sdk_status) == expected


# ============================================================
# Side mapping
# ============================================================


class TestSideMapping:
    def test_buy_to_sdk(self):
        assert _side_to_sdk(Side.BUY) == SdkOrderSide.BUY

    def test_sell_to_sdk(self):
        assert _side_to_sdk(Side.SELL) == SdkOrderSide.SELL

    def test_yes_to_sdk(self):
        assert _side_to_sdk(Side.YES) == SdkOrderSide.BUY

    def test_no_to_sdk(self):
        assert _side_to_sdk(Side.NO) == SdkOrderSide.SELL

    def test_sdk_buy_to_sibyl(self):
        assert _sdk_side_to_sibyl(SdkOrderSide.BUY) == Side.BUY

    def test_sdk_sell_to_sibyl(self):
        assert _sdk_side_to_sibyl(SdkOrderSide.SELL) == Side.SELL


# ============================================================
# SDK Order -> Sibyl Order
# ============================================================


def _make_sdk_order(**overrides) -> SdkOrder:
    """Build a minimal SDK Order for testing."""
    defaults = {
        "order_id": "abc-def-123",
        "instrument": OrderInstrument(symbol="AAPL", type=SdkInstrumentType.EQUITY),
        "type": SdkOrderType.LIMIT,
        "side": SdkOrderSide.BUY,
        "status": SdkOrderStatus.NEW,
        "quantity": Decimal("10"),
        "limit_price": Decimal("150.25"),
        "created_at": datetime(2026, 4, 10, 12, 0, 0, tzinfo=UTC),
    }
    defaults.update(overrides)
    return SdkOrder(**defaults)


class TestSdkOrderToSibyl:
    def test_basic_conversion(self):
        sdk_order = _make_sdk_order()
        order = sdk_order_to_sibyl(sdk_order)

        assert order.order_id == "abc-def-123"
        assert order.contract_id == "AAPL"
        assert order.side == Side.BUY
        assert order.price_cents == 15025
        assert order.quantity == 10
        assert order.status == OrderStatus.PENDING
        assert order.exchange_order_id == "abc-def-123"

    def test_filled_order(self):
        sdk_order = _make_sdk_order(
            status=SdkOrderStatus.FILLED,
            filled_quantity=Decimal("10"),
            average_price=Decimal("150.00"),
        )
        order = sdk_order_to_sibyl(sdk_order)

        assert order.status == OrderStatus.FILLED
        assert order.filled_quantity == 10
        assert order.avg_fill_price_cents == 15000

    def test_sell_side(self):
        sdk_order = _make_sdk_order(side=SdkOrderSide.SELL)
        order = sdk_order_to_sibyl(sdk_order)

        assert order.side == Side.SELL

    def test_strategy_tag(self):
        order = sdk_order_to_sibyl(_make_sdk_order(), strategy="momentum")
        assert order.strategy == "momentum"

    def test_zero_price_clamped_to_1(self):
        sdk_order = _make_sdk_order(limit_price=None, average_price=None)
        order = sdk_order_to_sibyl(sdk_order)
        assert order.price_cents == 1

    def test_zero_quantity_clamped_to_1(self):
        sdk_order = _make_sdk_order(quantity=None)
        order = sdk_order_to_sibyl(sdk_order)
        assert order.quantity == 1


# ============================================================
# SDK Position -> Sibyl Position
# ============================================================


def _make_portfolio_position(**overrides) -> PortfolioPosition:
    """Build a minimal PortfolioPosition for testing."""
    # Use camelCase dict for Pydantic alias resolution
    defaults = {
        "instrument": {"symbol": "TSLA", "name": "Tesla Inc", "type": "EQUITY"},
        "quantity": "15",
        "costBasis": {"totalCost": "3000.00", "unitCost": "200.00"},
    }
    defaults.update(overrides)
    return PortfolioPosition(**defaults)


class TestSdkPositionToSibyl:
    def test_whole_share_position(self):
        pos = sdk_position_to_sibyl(_make_portfolio_position())

        assert pos is not None
        assert pos.contract_id == "TSLA"
        assert pos.side == Side.BUY
        assert pos.quantity == 15
        assert pos.avg_entry_cents == 20000
        assert pos.domain == "equities"

    def test_fractional_position_filtered(self):
        pos = sdk_position_to_sibyl(_make_portfolio_position(quantity="0.5"))
        assert pos is None

    def test_no_cost_basis(self):
        pos = sdk_position_to_sibyl(_make_portfolio_position(costBasis=None))
        assert pos is not None
        assert pos.avg_entry_cents == 0

    def test_short_position_returned_with_sell(self):
        pos = sdk_position_to_sibyl(_make_portfolio_position(quantity="-5"))
        assert pos is not None
        assert pos.side == Side.SELL
        assert pos.quantity == 5

    def test_fractional_short_position_filtered(self):
        pos = sdk_position_to_sibyl(_make_portfolio_position(quantity="-0.5"))
        assert pos is None

    def test_current_price_marked_from_last_price(self):
        # Dashboard audit C1 follow-up: current_price_cents flows from the SDK
        # Price wrapper's NESTED last_price (not the wrapper itself), so
        # PublicReconciler can mark-to-market.
        pos = sdk_position_to_sibyl(
            _make_portfolio_position(
                lastPrice={"lastPrice": "210.50", "timestamp": "2026-06-02T18:00:00Z"}
            )
        )
        assert pos is not None
        assert pos.current_price_cents == 21050

    def test_no_last_price_leaves_unmarked(self):
        # No last_price → None (fail-soft, not a fabricated mark).
        pos = sdk_position_to_sibyl(_make_portfolio_position())
        assert pos is not None
        assert pos.current_price_cents is None


# ============================================================
# Quote -> OrderBook / MarketData
# ============================================================


def _make_quote(**overrides) -> SdkQuote:
    """Build a minimal SDK Quote for testing."""
    defaults = {
        "instrument": OrderInstrument(symbol="AAPL", type=SdkInstrumentType.EQUITY),
        "outcome": QuoteOutcome.SUCCESS,
        "last": Decimal("150.00"),
        "bid": Decimal("149.90"),
        "bid_size": 100,
        "ask": Decimal("150.10"),
        "ask_size": 200,
        "volume": 50000,
        "open_interest": 0,
    }
    defaults.update(overrides)
    return SdkQuote(**defaults)


class TestQuoteToOrderbook:
    def test_basic(self):
        ob = sdk_quote_to_orderbook(_make_quote(), "AAPL")

        assert ob.contract_id == "AAPL"
        assert len(ob.yes_bids) == 1
        assert len(ob.yes_asks) == 1
        assert ob.yes_bids[0].price_cents == 14990
        assert ob.yes_bids[0].quantity == 100
        assert ob.yes_asks[0].price_cents == 15010
        assert ob.yes_asks[0].quantity == 200

    def test_no_bid(self):
        ob = sdk_quote_to_orderbook(_make_quote(bid=None), "AAPL")
        assert len(ob.yes_bids) == 0

    def test_no_ask(self):
        ob = sdk_quote_to_orderbook(_make_quote(ask=None), "AAPL")
        assert len(ob.yes_asks) == 0


class TestQuoteToMarketData:
    def test_basic(self):
        md = sdk_quote_to_market_data(_make_quote(), "AAPL")

        assert md.contract_id == "AAPL"
        assert md.last_price_cents == 15000
        assert md.yes_bid_cents == 14990
        assert md.yes_ask_cents == 15010
        assert md.volume_24h == 50000
        assert md.open_interest == 0


# ============================================================
# Build order request
# ============================================================


class TestBuildOrderRequest:
    def test_creates_valid_request(self):
        order = Order(
            order_id="my-order",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15025,
            quantity=10,
        )
        request = build_order_request(order)

        assert request.instrument.symbol == "AAPL"
        assert request.instrument.type == SdkInstrumentType.EQUITY
        assert request.order_side == SdkOrderSide.BUY
        assert request.order_type == SdkOrderType.LIMIT
        assert request.quantity == Decimal("10")
        assert request.limit_price == Decimal("150.25")
        # order_id should be a valid UUID4 (not the Sibyl order_id)
        assert request.order_id != "my-order"
        assert len(request.order_id) == 36  # UUID format

    def test_sell_order(self):
        order = Order(
            order_id="sell-1",
            contract_id="TSLA",
            side=Side.SELL,
            price_cents=25000,
            quantity=5,
        )
        request = build_order_request(order)

        assert request.order_side == SdkOrderSide.SELL
        assert request.limit_price == Decimal("250.00")

    def test_core_session_default(self):
        order = Order(
            order_id="x",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15000,
            quantity=1,
        )
        request = build_order_request(order)
        assert request.equity_market_session.value == "CORE"

    def test_extended_session(self):
        order = Order(
            order_id="x",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15000,
            quantity=1,
        )
        request = build_order_request(order, extended_hours=True)
        assert request.equity_market_session.value == "EXTENDED"


# ============================================================
# Instrument to Contract
# ============================================================


class TestInstrumentToContract:
    def test_equity(self):
        c = sdk_instrument_to_contract("AAPL", SdkInstrumentType.EQUITY)
        assert c.contract_id == "AAPL"
        assert c.contract_type == ContractType.EQUITY
        assert c.asset_class == "equity"
        assert c.domain == "equities"

    def test_option(self):
        c = sdk_instrument_to_contract("AAPL250620C00150000", SdkInstrumentType.OPTION)
        assert c.contract_type == ContractType.EQUITY_OPTION
        assert c.asset_class == "option"

    def test_crypto(self):
        c = sdk_instrument_to_contract("BTC-USD", SdkInstrumentType.CRYPTO)
        assert c.contract_type == ContractType.CUSTOM
        assert c.asset_class == "crypto"
