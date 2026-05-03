"""Tests for IBKR TWS client — mock Gateway, product inference, ABC methods."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.exchanges.ibkr.auth import IBKRAuth
from sibyl.exchanges.ibkr.client import IBKRClient, IBKRClientConfig, IBKRProductType
from sibyl.markets.base import (
    ContractNotFoundError,
    OrderStatus,
)


@pytest.fixture()
def auth() -> IBKRAuth:
    return IBKRAuth(host="127.0.0.1", port=4002, client_id=1, paper=True)


@pytest.fixture()
def client(auth: IBKRAuth) -> IBKRClient:
    return IBKRClient(auth=auth, config=IBKRClientConfig())


# ---------------------------------------------------------------------------
# Product type inference
# ---------------------------------------------------------------------------


class TestProductInference:
    """Test contract_id → IBKRProductType mapping."""

    def test_equity_default(self, client: IBKRClient):
        assert client._infer_product("AAPL") == IBKRProductType.EQUITY

    def test_equity_lowercase(self, client: IBKRClient):
        assert client._infer_product("msft") == IBKRProductType.EQUITY

    def test_futures_mbt(self, client: IBKRClient):
        assert client._infer_product("MBTX24") == IBKRProductType.FUTURES

    def test_futures_met(self, client: IBKRClient):
        assert client._infer_product("METH24") == IBKRProductType.FUTURES

    def test_futures_fut_keyword(self, client: IBKRClient):
        assert client._infer_product("BTCFUT2412") == IBKRProductType.FUTURES

    def test_forecastex_prefix(self, client: IBKRClient):
        assert client._infer_product("FORECASTEX-CPI-ABOVE-3") == IBKRProductType.FORECASTEX

    def test_forecastex_fx_prefix(self, client: IBKRClient):
        assert client._infer_product("FX-NFP-ABOVE-200K") == IBKRProductType.FORECASTEX

    def test_is_forecastex(self, client: IBKRClient):
        assert client._is_forecastex("FX-TEMP-NYC-ABOVE-80") is True
        assert client._is_forecastex("AAPL") is False


# ---------------------------------------------------------------------------
# Contract spec building
# ---------------------------------------------------------------------------


class TestContractSpecBuilding:
    """Test _build_contract_spec dispatch and caching."""

    def test_equity_spec(self, client: IBKRClient):
        spec = client._build_contract_spec("AAPL")
        assert spec.symbol == "AAPL"
        assert spec.sec_type == "STK"
        assert spec.exchange == "SMART"

    def test_futures_spec(self, client: IBKRClient):
        spec = client._build_contract_spec("MBTX24")
        assert spec.sec_type == "FUT"
        assert spec.exchange == "CME"

    def test_forecastex_spec(self, client: IBKRClient):
        spec = client._build_contract_spec("FORECASTEX-CPI-ABOVE-3")
        assert spec.sec_type == "OPT"
        assert spec.exchange == "FORECASTX"
        # Should strip the FORECASTEX- prefix from symbol
        assert spec.symbol == "CPI-ABOVE-3"

    def test_fx_prefix_strip(self, client: IBKRClient):
        spec = client._build_contract_spec("FX-TEMP-NYC-80")
        assert spec.symbol == "TEMP-NYC-80"

    def test_contract_caching(self, client: IBKRClient):
        spec1 = client._build_contract_spec("AAPL")
        spec2 = client._build_contract_spec("AAPL")
        assert spec1 is spec2  # Exact same object from cache

    def test_different_contracts_not_cached(self, client: IBKRClient):
        spec1 = client._build_contract_spec("AAPL")
        spec2 = client._build_contract_spec("MSFT")
        assert spec1 is not spec2


# ---------------------------------------------------------------------------
# Connection lifecycle
# ---------------------------------------------------------------------------


class TestConnectionLifecycle:
    """Test connect/close delegation to Gateway."""

    @pytest.mark.asyncio
    async def test_connect(self, client: IBKRClient):
        client._gateway.connect = AsyncMock()
        await client.connect()
        client._gateway.connect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_close(self, client: IBKRClient):
        client._gateway.disconnect = AsyncMock()
        await client.close()
        client._gateway.disconnect.assert_awaited_once()


# ---------------------------------------------------------------------------
# Account methods (mocked Gateway)
# ---------------------------------------------------------------------------


class TestGetBalanceCents:
    """Test get_balance_cents with mock account summary."""

    @pytest.mark.asyncio
    async def test_balance_from_net_liquidation(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib.accountSummary.return_value = [
            SimpleNamespace(tag="NetLiquidation", currency="USD", value="15234.56"),
            SimpleNamespace(tag="TotalCash", currency="USD", value="5000.00"),
        ]

        balance = await client.get_balance_cents()
        assert balance == 1523456  # $15,234.56 → 1,523,456 cents

    @pytest.mark.asyncio
    async def test_balance_fallback_zero(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        # No NetLiquidation tag
        mock_ib.accountSummary.return_value = [
            SimpleNamespace(tag="BuyingPower", currency="USD", value="10000"),
        ]

        balance = await client.get_balance_cents()
        assert balance == 0


class TestGetPositions:
    """Test get_positions parsing."""

    @pytest.mark.asyncio
    async def test_equity_positions(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib.positions.return_value = [
            SimpleNamespace(
                contract=SimpleNamespace(symbol="AAPL", exchange="SMART"),
                position=100,
                avgCost=150.25,
            ),
        ]

        positions = await client.get_positions()
        assert len(positions) == 1
        assert positions[0].contract_id == "AAPL"
        assert positions[0].quantity == 100

    @pytest.mark.asyncio
    async def test_forecastex_positions(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib.positions.return_value = [
            SimpleNamespace(
                contract=SimpleNamespace(symbol="CPI-ABOVE-3", exchange="FORECASTEX"),
                position=50,
                avgCost=0.65,
            ),
        ]

        positions = await client.get_positions()
        assert len(positions) == 1
        assert positions[0].contract_id == "CPI-ABOVE-3"

    @pytest.mark.asyncio
    async def test_empty_positions(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib
        mock_ib.positions.return_value = []

        positions = await client.get_positions()
        assert positions == []

    @pytest.mark.asyncio
    async def test_es_futures_position_carries_multiplier_50(self, client: IBKRClient):
        """A FUT-typed ES position must populate Position.multiplier=50 from
        the FuturesContractRegistry. Without this, P&L is 50x too small."""
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib.positions.return_value = [
            SimpleNamespace(
                contract=SimpleNamespace(symbol="ES", exchange="CME", secType="FUT"),
                position=1,
                avgCost=5275.00,
            ),
        ]

        positions = await client.get_positions()
        assert len(positions) == 1
        assert positions[0].contract_id == "ES"
        assert positions[0].multiplier == 50

    @pytest.mark.asyncio
    async def test_zn_futures_position_carries_multiplier_1000(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib.positions.return_value = [
            SimpleNamespace(
                contract=SimpleNamespace(symbol="ZN", exchange="CBOT", secType="FUT"),
                position=2,
                avgCost=110.5,
            ),
        ]

        positions = await client.get_positions()
        assert positions[0].multiplier == 1000

    @pytest.mark.asyncio
    async def test_unknown_futures_root_falls_back_to_multiplier_1(self, client: IBKRClient):
        """An unrecognized FUT root logs a warning and falls back to
        multiplier=1 — operator-visible signal that P&L will be wrong."""
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib.positions.return_value = [
            SimpleNamespace(
                contract=SimpleNamespace(symbol="XYZ", exchange="CME", secType="FUT"),
                position=1,
                avgCost=100.0,
            ),
        ]

        positions = await client.get_positions()
        assert positions[0].multiplier == 1

    @pytest.mark.asyncio
    async def test_equity_position_unaffected_by_futures_registry(self, client: IBKRClient):
        """Equity positions (no secType=FUT) keep multiplier=1 — backwards-compat."""
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib.positions.return_value = [
            SimpleNamespace(
                contract=SimpleNamespace(symbol="AAPL", exchange="SMART", secType="STK"),
                position=100,
                avgCost=150.25,
            ),
        ]

        positions = await client.get_positions()
        assert positions[0].multiplier == 1


# ---------------------------------------------------------------------------
# Order methods
# ---------------------------------------------------------------------------


class TestCancelOrder:
    """Test cancel_order with mock open trades."""

    @pytest.mark.asyncio
    async def test_cancel_found(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_trade = SimpleNamespace(
            order=SimpleNamespace(orderId=42, action="BUY", lmtPrice=150.0, totalQuantity=10),
            contract=SimpleNamespace(symbol="AAPL", exchange="SMART"),
        )
        mock_ib.openTrades.return_value = [mock_trade]

        order = await client.cancel_order("42")
        assert order.status == OrderStatus.CANCELLED
        mock_ib.cancelOrder.assert_called_once_with(mock_trade.order)

    @pytest.mark.asyncio
    async def test_cancel_not_found(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib
        mock_ib.openTrades.return_value = []

        with pytest.raises(ContractNotFoundError, match="not found"):
            await client.cancel_order("999")


class TestGetOrder:
    """Test get_order with mock open trades."""

    @pytest.mark.asyncio
    async def test_get_open_order(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_trade = SimpleNamespace(
            order=SimpleNamespace(orderId=100, action="BUY", lmtPrice=150.50),
            contract=SimpleNamespace(symbol="AAPL"),
            orderStatus=SimpleNamespace(
                status="Submitted",
                filled=0,
                remaining=10,
                avgFillPrice=0,
            ),
        )
        mock_ib.openTrades.return_value = [mock_trade]

        order = await client.get_order("100")
        assert order.order_id == "100"
        assert order.status == OrderStatus.OPEN
        assert order.price_cents == 15050  # $150.50

    @pytest.mark.asyncio
    async def test_get_order_not_found(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib
        mock_ib.openTrades.return_value = []

        with pytest.raises(ContractNotFoundError, match="not found"):
            await client.get_order("999")


# ---------------------------------------------------------------------------
# Market data
# ---------------------------------------------------------------------------


class TestGetMarketData:
    """Test get_market_data with mock tickers."""

    @pytest.mark.asyncio
    async def test_equity_ticker(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        # Mock ib_async to prevent ImportError in _to_ib_contract
        mock_ib_module = MagicMock()
        mock_contract = MagicMock()
        mock_ib_module.Contract.return_value = mock_contract
        sys.modules["ib_async"] = mock_ib_module

        mock_ticker = SimpleNamespace(bid=150.00, ask=150.10, last=150.05, volume=1000000)
        mock_ib.reqTickersAsync = AsyncMock(return_value=[mock_ticker])

        data = await client.get_market_data("AAPL")
        assert data.contract_id == "AAPL"
        assert data.yes_bid_cents == 15000  # $150.00 → 15000 cents
        assert data.yes_ask_cents == 15010  # $150.10 → 15010 cents

        del sys.modules["ib_async"]

    @pytest.mark.asyncio
    async def test_no_data_raises(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib_module = MagicMock()
        sys.modules["ib_async"] = mock_ib_module

        mock_ib.reqTickersAsync = AsyncMock(return_value=[])

        with pytest.raises(ContractNotFoundError, match="No data"):
            await client.get_market_data("INVALID")

        del sys.modules["ib_async"]


class TestGetOrderbook:
    """Test get_orderbook with mock ticker data."""

    @pytest.mark.asyncio
    async def test_orderbook_equity(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib_module = MagicMock()
        sys.modules["ib_async"] = mock_ib_module

        mock_ticker = SimpleNamespace(bid=150.00, bidSize=200, ask=150.10, askSize=300)
        mock_ib.reqTickersAsync = AsyncMock(return_value=[mock_ticker])

        ob = await client.get_orderbook("AAPL")
        assert ob.contract_id == "AAPL"
        assert len(ob.yes_bids) > 0
        assert len(ob.yes_asks) > 0

        del sys.modules["ib_async"]

    @pytest.mark.asyncio
    async def test_orderbook_empty(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib_module = MagicMock()
        sys.modules["ib_async"] = mock_ib_module

        mock_ib.reqTickersAsync = AsyncMock(return_value=[])

        ob = await client.get_orderbook("AAPL")
        assert ob.contract_id == "AAPL"
        assert len(ob.yes_bids) == 0
        assert len(ob.yes_asks) == 0

        del sys.modules["ib_async"]


# ---------------------------------------------------------------------------
# Contract details
# ---------------------------------------------------------------------------


class TestGetContract:
    """Test get_contract with mock contract details."""

    @pytest.mark.asyncio
    async def test_equity_contract(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib_module = MagicMock()
        sys.modules["ib_async"] = mock_ib_module

        mock_details = SimpleNamespace(
            contract=SimpleNamespace(
                conId=265598,
                symbol="AAPL",
                secType="STK",
                exchange="SMART",
                lastTradeDateOrContractMonth="",
            ),
            longName="Apple Inc",
        )
        mock_ib.reqContractDetailsAsync = AsyncMock(return_value=[mock_details])

        contract = await client.get_contract("AAPL")
        assert contract.contract_id == "265598"
        assert "Apple" in contract.title

        del sys.modules["ib_async"]

    @pytest.mark.asyncio
    async def test_contract_not_found(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_ib_module = MagicMock()
        sys.modules["ib_async"] = mock_ib_module

        mock_ib.reqContractDetailsAsync = AsyncMock(return_value=[])

        with pytest.raises(ContractNotFoundError, match="not found"):
            await client.get_contract("INVALID")

        del sys.modules["ib_async"]


# ---------------------------------------------------------------------------
# Fills
# ---------------------------------------------------------------------------


class TestGetFills:
    """Test get_fills parsing."""

    @pytest.mark.asyncio
    async def test_get_all_fills(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_exec = SimpleNamespace(
            contract=SimpleNamespace(symbol="AAPL"),
            execution=SimpleNamespace(
                execId="0001",
                orderId=42,
                side="BOT",
                price=150.50,
                shares=100,
                time=SimpleNamespace(timestamp=lambda: 1700000000.0),
            ),
            commissionReport=SimpleNamespace(commission=1.50),
        )
        mock_ib.executions.return_value = [mock_exec]

        fills = await client.get_fills()
        assert len(fills) == 1
        assert fills[0].order_id == "42"
        assert fills[0].price_cents == 15050

    @pytest.mark.asyncio
    async def test_get_fills_filtered(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        mock_exec1 = SimpleNamespace(
            contract=SimpleNamespace(symbol="AAPL"),
            execution=SimpleNamespace(
                execId="0001",
                orderId=42,
                side="BOT",
                price=150.50,
                shares=100,
                time=SimpleNamespace(timestamp=lambda: 1700000000.0),
            ),
            commissionReport=SimpleNamespace(commission=1.50),
        )
        mock_exec2 = SimpleNamespace(
            contract=SimpleNamespace(symbol="MSFT"),
            execution=SimpleNamespace(
                execId="0002",
                orderId=43,
                side="SLD",
                price=380.00,
                shares=50,
                time=SimpleNamespace(timestamp=lambda: 1700000100.0),
            ),
            commissionReport=SimpleNamespace(commission=0.75),
        )
        mock_ib.executions.return_value = [mock_exec1, mock_exec2]

        fills = await client.get_fills(order_id="42")
        assert len(fills) == 1
        assert fills[0].order_id == "42"

    @pytest.mark.asyncio
    async def test_get_fills_empty(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib
        mock_ib.executions.return_value = []

        fills = await client.get_fills()
        assert fills == []


# ---------------------------------------------------------------------------
# Cancel all
# ---------------------------------------------------------------------------


class TestCancelAll:
    """Test cancel_all_orders."""

    @pytest.mark.asyncio
    async def test_global_cancel(self, client: IBKRClient):
        client._gateway.ensure_connected = AsyncMock()
        mock_ib = MagicMock()
        client._gateway._ib = mock_ib

        result = await client.cancel_all_orders()
        assert result == 0
        mock_ib.reqGlobalCancel.assert_called_once()


# ---------------------------------------------------------------------------
# ForecastEx integration
# ---------------------------------------------------------------------------


class TestForecastExIntegration:
    """Test ForecastEx-specific client behavior."""

    def test_forecastex_helper_accessible(self, client: IBKRClient):
        assert client.forecastex is not None

    def test_forecastex_product_detection(self, client: IBKRClient):
        assert client._is_forecastex("FORECASTEX-CPI-ABOVE-3")
        assert client._is_forecastex("FX-TEMP-NYC-80")
        assert not client._is_forecastex("AAPL")
        assert not client._is_forecastex("MBTX24")


# ---------------------------------------------------------------------------
# Client configuration
# ---------------------------------------------------------------------------


class TestClientConfig:
    """Test IBKRClientConfig defaults and customization."""

    def test_default_config(self, client: IBKRClient):
        assert client._config.default_product == IBKRProductType.EQUITY
        assert client._config.max_reconnect_attempts == 5

    def test_custom_config(self, auth: IBKRAuth):
        config = IBKRClientConfig(
            default_product=IBKRProductType.FUTURES,
            max_reconnect_attempts=10,
            reconnect_delay_seconds=2.0,
        )
        c = IBKRClient(auth=auth, config=config)
        assert c._config.default_product == IBKRProductType.FUTURES
        assert c._config.max_reconnect_attempts == 10
