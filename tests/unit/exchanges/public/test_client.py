"""Tests for Public.com REST client with mocked SDK."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("public_api_sdk", reason="public_api_sdk not installed")

from public_api_sdk.exceptions import (
    AuthenticationError as SdkAuthenticationError,
)
from public_api_sdk.exceptions import (
    NotFoundError as SdkNotFoundError,
)
from public_api_sdk.exceptions import (
    RateLimitError as SdkRateLimitError,
)
from public_api_sdk.exceptions import (
    ServerError as SdkServerError,
)
from public_api_sdk.exceptions import (
    ValidationError as SdkValidationError,
)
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
    Portfolio,
)
from public_api_sdk.models.quote import Quote as SdkQuote
from public_api_sdk.models.quote import QuoteOutcome

from sibyl.exchanges.public.auth import PublicAuth
from sibyl.exchanges.public.client import PublicClient
from sibyl.markets.base import (
    ContractNotFoundError,
    InsufficientBalanceError,
    MarketConnectionError,
    MarketError,
    Order,
    OrderRejectedError,
    OrderStatus,
    RateLimitError,
    Side,
)

# ============================================================
# Helpers
# ============================================================


def _make_auth() -> PublicAuth:
    return PublicAuth(api_secret="test-secret", account_id="TEST123")


def _make_client_with_mock() -> tuple[PublicClient, AsyncMock]:
    """Create a PublicClient with a mocked SDK client injected."""
    auth = _make_auth()
    client = PublicClient(auth=auth)
    mock_sdk = AsyncMock()
    client._sdk = mock_sdk
    return client, mock_sdk


def _make_sdk_order(**overrides) -> SdkOrder:
    defaults = {
        "order_id": "order-uuid-1",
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


def _make_portfolio(**overrides) -> Portfolio:
    # SDK Pydantic models use camelCase aliases for required fields.
    # Portfolio fields: accountId, accountType, buyingPower (all aliased).
    defaults = {
        "accountId": "TEST123",
        "accountType": "BROKERAGE",
        "buyingPower": {
            "cashOnlyBuyingPower": "1000",
            "buyingPower": "5000",
            "optionsBuyingPower": "2500",
        },
        "equity": [
            {"type": "STOCK", "value": "5000", "percentageOfPortfolio": "75"},
            {"type": "CASH", "value": "1500", "percentageOfPortfolio": "25"},
        ],
        "positions": [
            {
                "instrument": {"symbol": "AAPL", "name": "Apple Inc", "type": "EQUITY"},
                "quantity": "10",
                "costBasis": {"totalCost": "1500.00", "unitCost": "150.00"},
            },
            {
                "instrument": {"symbol": "XOM", "name": "Exxon Mobil", "type": "EQUITY"},
                "quantity": "0.15",
                "costBasis": {"totalCost": "22.50", "unitCost": "150.00"},
            },
        ],
        "orders": [],
    }
    defaults.update(overrides)
    return Portfolio(**defaults)


def _make_quote(symbol: str = "AAPL") -> SdkQuote:
    return SdkQuote(
        instrument=OrderInstrument(symbol=symbol, type=SdkInstrumentType.EQUITY),
        outcome=QuoteOutcome.SUCCESS,
        last=Decimal("150.00"),
        bid=Decimal("149.90"),
        bid_size=100,
        ask=Decimal("150.10"),
        ask_size=200,
        volume=50000,
        open_interest=0,
    )


# ============================================================
# Place Order
# ============================================================


class TestPlaceOrder:
    @pytest.mark.asyncio
    async def test_place_order_success(self):
        client, mock_sdk = _make_client_with_mock()
        mock_new_order = MagicMock()
        mock_new_order.order_id = "exchange-order-id"
        mock_sdk.place_order.return_value = mock_new_order

        order = Order(
            order_id="my-order",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15025,
            quantity=10,
        )
        result = await client.place_order(order)

        mock_sdk.place_order.assert_called_once()
        assert result.exchange_order_id == "exchange-order-id"
        assert result.status == OrderStatus.PENDING

    @pytest.mark.asyncio
    async def test_place_order_validation_error(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.place_order.side_effect = SdkValidationError("Invalid symbol")

        order = Order(
            order_id="bad-order",
            contract_id="INVALID",
            side=Side.BUY,
            price_cents=100,
            quantity=1,
        )
        with pytest.raises(OrderRejectedError):
            await client.place_order(order)

    @pytest.mark.asyncio
    async def test_place_order_insufficient_funds(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.place_order.side_effect = SdkValidationError("Insufficient buying power")

        order = Order(
            order_id="broke",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15025,
            quantity=1000,
        )
        with pytest.raises(InsufficientBalanceError):
            await client.place_order(order)


# ============================================================
# Cancel Order
# ============================================================


class TestCancelOrder:
    @pytest.mark.asyncio
    async def test_cancel_and_get(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.cancel_order.return_value = None
        mock_sdk.get_order.return_value = _make_sdk_order(status=SdkOrderStatus.CANCELLED)

        result = await client.cancel_order("order-uuid-1")

        mock_sdk.cancel_order.assert_called_once_with("order-uuid-1")
        mock_sdk.get_order.assert_called_once_with("order-uuid-1")
        assert result.status == OrderStatus.CANCELLED


# ============================================================
# Get Order
# ============================================================


class TestGetOrder:
    @pytest.mark.asyncio
    async def test_get_order(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_order.return_value = _make_sdk_order(
            status=SdkOrderStatus.FILLED,
            filled_quantity=Decimal("10"),
            average_price=Decimal("150.00"),
        )

        result = await client.get_order("order-uuid-1")

        assert result.status == OrderStatus.FILLED
        assert result.filled_quantity == 10
        assert result.avg_fill_price_cents == 15000


# ============================================================
# Get Positions
# ============================================================


class TestGetPositions:
    @pytest.mark.asyncio
    async def test_filters_fractional_positions(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_portfolio.return_value = _make_portfolio()

        positions = await client.get_positions()

        # Only AAPL (10 shares), not XOM (0.15 shares)
        assert len(positions) == 1
        assert positions[0].contract_id == "AAPL"
        assert positions[0].quantity == 10

    @pytest.mark.asyncio
    async def test_empty_portfolio(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_portfolio.return_value = _make_portfolio(positions=[])

        positions = await client.get_positions()
        assert positions == []

    @pytest.mark.asyncio
    async def test_the_snapshot_reports_the_fractional_holding_it_drops(self):
        """#2508: XOM (0.15 shares) is not a Position, but Public holds it. The
        snapshot names it, so the reconciler never reads it as absent at the broker."""
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_portfolio.return_value = _make_portfolio()

        snap = await client.get_positions_snapshot()

        assert [p.contract_id for p in snap.positions] == ["AAPL"]
        assert [(d.contract_id, d.side, d.raw_quantity) for d in snap.dropped] == [
            ("XOM", Side.BUY, "0.15")
        ]
        assert snap.raw_count == 2


# ============================================================
# Get Balance
# ============================================================


class TestGetBalance:
    @pytest.mark.asyncio
    async def test_sums_equity(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_portfolio.return_value = _make_portfolio()

        balance = await client.get_balance_cents()

        # 5000 + 1500 = 6500 dollars = 650000 cents
        assert balance == 650000


class TestGetBuyingPower:
    @pytest.mark.asyncio
    async def test_returns_cash_only_buying_power(self):
        # ADR-020 follow-up: cash_floor must see CASH-ONLY buying power, NOT
        # total equity. _make_portfolio: cashOnlyBuyingPower=1000 → 100000 cents,
        # distinct from 650000 (total equity) and 150000 (CASH equity entry).
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_portfolio.return_value = _make_portfolio()

        bp = await client.get_buying_power_cents()

        assert bp == 100000

    @pytest.mark.asyncio
    async def test_falls_back_to_cash_equity_when_no_buying_power_object(self):
        # SDK omits the buying_power object → fall back to the CASH equity entry
        # (still tighter + capital-safer than total equity).
        from types import SimpleNamespace

        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_portfolio.return_value = SimpleNamespace(
            buying_power=None,
            equity=[
                SimpleNamespace(type="STOCK", value=Decimal("5000")),
                SimpleNamespace(type="CASH", value=Decimal("1500")),
            ],
        )

        bp = await client.get_buying_power_cents()

        assert bp == 150000

    @pytest.mark.asyncio
    async def test_returns_zero_when_no_cash_signal(self):
        # No buying_power object AND no CASH entry → 0 (fail-closed: block buys,
        # never fall back to total equity, which is the bug being fixed).
        from types import SimpleNamespace

        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_portfolio.return_value = SimpleNamespace(
            buying_power=None,
            equity=[SimpleNamespace(type="STOCK", value=Decimal("5000"))],
        )

        bp = await client.get_buying_power_cents()

        assert bp == 0


# ============================================================
# Get Orderbook
# ============================================================


class TestGetOrderbook:
    @pytest.mark.asyncio
    async def test_single_level_book(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_quotes.return_value = [_make_quote()]

        ob = await client.get_orderbook("AAPL")

        assert ob.contract_id == "AAPL"
        assert ob.best_bid_cents == 14990
        assert ob.best_ask_cents == 15010

    @pytest.mark.asyncio
    async def test_no_quote_raises(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_quotes.return_value = []

        with pytest.raises(ContractNotFoundError):
            await client.get_orderbook("FAKE")


# ============================================================
# Get Market Data
# ============================================================


class TestGetMarketData:
    @pytest.mark.asyncio
    async def test_market_data(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_quotes.return_value = [_make_quote()]

        md = await client.get_market_data("AAPL")

        assert md.last_price_cents == 15000
        assert md.yes_bid_cents == 14990
        assert md.yes_ask_cents == 15010
        assert md.volume_24h == 50000


# ============================================================
# Get Contract
# ============================================================


class TestGetContract:
    @pytest.mark.asyncio
    async def test_equity_contract(self):
        client, mock_sdk = _make_client_with_mock()
        mock_instrument = MagicMock()
        mock_instrument.instrument = OrderInstrument(symbol="AAPL", type=SdkInstrumentType.EQUITY)
        mock_sdk.get_instrument.return_value = mock_instrument

        contract = await client.get_contract("AAPL")

        assert contract.contract_id == "AAPL"
        assert contract.asset_class == "equity"
        assert contract.domain == "equities"


# ============================================================
# Get Fills
# ============================================================


class TestGetFills:
    @pytest.mark.asyncio
    async def test_fills_from_order(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_order.return_value = _make_sdk_order(
            status=SdkOrderStatus.FILLED,
            filled_quantity=Decimal("5"),
            average_price=Decimal("150.00"),
        )

        fills = await client.get_fills(order_id="order-uuid-1")

        assert len(fills) == 1
        assert fills[0].quantity == 5
        assert fills[0].price_cents == 15000
        assert fills[0].side == Side.BUY

    @pytest.mark.asyncio
    async def test_no_fills_for_unfilled_order(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_order.return_value = _make_sdk_order(
            filled_quantity=Decimal("0"),
        )

        fills = await client.get_fills(order_id="order-uuid-1")
        assert fills == []


# ============================================================
# Cancel All Orders
# ============================================================


class TestCancelAllOrders:
    @pytest.mark.asyncio
    async def test_cancels_active_orders(self):
        client, mock_sdk = _make_client_with_mock()
        active_order = _make_sdk_order(order_id="active-1")
        filled_order = _make_sdk_order(order_id="filled-1", status=SdkOrderStatus.FILLED)
        mock_sdk.get_portfolio.return_value = _make_portfolio(orders=[active_order, filled_order])
        mock_sdk.cancel_order.return_value = None

        count = await client.cancel_all_orders()

        assert count == 1
        mock_sdk.cancel_order.assert_called_once_with("active-1")


# ============================================================
# Error Mapping
# ============================================================


class TestErrorMapping:
    @pytest.mark.asyncio
    async def test_not_found(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_order.side_effect = SdkNotFoundError("Not found")

        with pytest.raises(ContractNotFoundError):
            await client.get_order("bad-id")

    @pytest.mark.asyncio
    async def test_rate_limit(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_quotes.side_effect = SdkRateLimitError(retry_after=5)

        with pytest.raises(RateLimitError) as exc_info:
            await client.get_orderbook("AAPL")
        assert exc_info.value.retry_after_ms == 5000

    @pytest.mark.asyncio
    async def test_auth_error(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_portfolio.side_effect = SdkAuthenticationError()

        with pytest.raises(MarketError, match="authentication failed"):
            await client.get_balance_cents()

    @pytest.mark.asyncio
    async def test_server_error(self):
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.get_portfolio.side_effect = SdkServerError()

        with pytest.raises(MarketConnectionError):
            await client.get_balance_cents()

    @pytest.mark.asyncio
    async def test_value_error_maps_to_rejected(self):
        """SDK raises ValueError for local validation (bad UUID, etc.)."""
        client, mock_sdk = _make_client_with_mock()
        mock_sdk.place_order.side_effect = ValueError("order_id must be UUID4")

        order = Order(
            order_id="bad",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15000,
            quantity=1,
        )
        with pytest.raises(OrderRejectedError, match="Validation failed"):
            await client.place_order(order)


# ============================================================
# Extended Hours
# ============================================================


class TestExtendedHours:
    @pytest.mark.asyncio
    async def test_place_order_extended(self):
        client, mock_sdk = _make_client_with_mock()
        mock_new_order = MagicMock()
        mock_new_order.order_id = "ext-order-id"
        mock_sdk.place_order.return_value = mock_new_order

        order = Order(
            order_id="ext",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15000,
            quantity=1,
        )
        result = await client.place_order_extended_hours(order)

        # Verify the order request passed to SDK has EXTENDED session
        call_args = mock_sdk.place_order.call_args
        order_request = call_args[0][0]
        assert order_request.equity_market_session.value == "EXTENDED"
        assert result.exchange_order_id == "ext-order-id"


# ============================================================
# Price Streaming
# ============================================================


class TestPriceStreaming:
    @pytest.mark.asyncio
    async def test_subscribe(self):
        client, mock_sdk = _make_client_with_mock()
        mock_stream = AsyncMock()
        mock_stream.subscribe.return_value = "sub-123"
        mock_sdk.price_stream = mock_stream

        async def on_change(change):
            pass

        sub_id = await client.subscribe_prices(
            ["AAPL", "TSLA"], on_change, polling_frequency_seconds=2.0
        )

        assert sub_id == "sub-123"
        mock_stream.subscribe.assert_called_once()

    @pytest.mark.asyncio
    async def test_unsubscribe(self):
        client, mock_sdk = _make_client_with_mock()
        mock_stream = AsyncMock()
        mock_stream.unsubscribe.return_value = True
        mock_sdk.price_stream = mock_stream

        result = await client.unsubscribe_prices("sub-123")
        assert result is True

    @pytest.mark.asyncio
    async def test_unsubscribe_all(self):
        client, mock_sdk = _make_client_with_mock()
        mock_stream = AsyncMock()
        mock_sdk.price_stream = mock_stream

        await client.unsubscribe_all_prices()
        mock_stream.unsubscribe_all.assert_called_once()


# ============================================================
# Place Order Tracked
# ============================================================


class TestPlaceOrderTracked:
    @pytest.mark.asyncio
    async def test_returns_async_new_order(self):
        client, mock_sdk = _make_client_with_mock()
        mock_new_order = MagicMock()
        mock_new_order.order_id = "tracked-order-id"
        mock_sdk.place_order.return_value = mock_new_order

        order = Order(
            order_id="track",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15000,
            quantity=5,
        )
        result = await client.place_order_tracked(order)

        assert result.order_id == "tracked-order-id"
        assert order.exchange_order_id == "tracked-order-id"
        assert order.status == OrderStatus.PENDING


# ============================================================
# Close
# ============================================================


class TestClose:
    @pytest.mark.asyncio
    async def test_close_sdk(self):
        client, mock_sdk = _make_client_with_mock()

        await client.close()

        mock_sdk.close.assert_called_once()
        assert client._sdk is None

    @pytest.mark.asyncio
    async def test_close_no_sdk(self):
        auth = _make_auth()
        client = PublicClient(auth=auth)
        # No SDK initialized — should not raise
        await client.close()
