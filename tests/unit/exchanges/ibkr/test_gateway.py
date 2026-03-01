"""Tests for IB Gateway connection lifecycle management."""

from __future__ import annotations

import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.exchanges.ibkr.auth import IBKRAuth
from sibyl.exchanges.ibkr.gateway import GatewayConnection, GatewayStatus
from sibyl.markets.base import ConnectionError as MarketConnectionError


@pytest.fixture()
def auth() -> IBKRAuth:
    return IBKRAuth(host="127.0.0.1", port=4002, client_id=1)


@pytest.fixture()
def gateway(auth: IBKRAuth) -> GatewayConnection:
    return GatewayConnection(auth, max_reconnect_attempts=1, reconnect_delay_seconds=0.01)


class TestGatewayStatus:
    """Test status tracking."""

    def test_default_status(self, gateway: GatewayConnection):
        assert gateway.status.connected is False
        assert gateway.status.account_id == ""
        assert gateway.status.reconnect_count == 0

    def test_is_connected_false_initially(self, gateway: GatewayConnection):
        assert gateway.is_connected is False


class TestGatewayConnect:
    """Test connection lifecycle."""

    @pytest.mark.asyncio()
    async def test_connect_success(self, gateway: GatewayConnection):
        """Mock ib_async.IB for successful connection."""
        mock_ib = MagicMock()
        mock_ib.connectAsync = AsyncMock()
        mock_ib.isConnected.return_value = True
        mock_ib.managedAccounts.return_value = ["DU1234567"]

        mock_ib_module = MagicMock()
        mock_ib_module.IB.return_value = mock_ib

        with patch.dict(sys.modules, {"ib_async": mock_ib_module}):
            await gateway.connect()
            assert gateway.status.connected is True
            assert gateway.status.account_id == "DU1234567"

    @pytest.mark.asyncio()
    async def test_connect_failure_raises(self, gateway: GatewayConnection):
        """Connection failure after retries raises MarketConnectionError."""
        mock_ib = MagicMock()
        mock_ib.connectAsync = AsyncMock(side_effect=OSError("Connection refused"))

        mock_ib_module = MagicMock()
        mock_ib_module.IB.return_value = mock_ib

        with patch.dict(sys.modules, {"ib_async": mock_ib_module}):
            with pytest.raises(MarketConnectionError, match="Failed to connect"):
                await gateway.connect()
            assert gateway.status.connected is False

    @pytest.mark.asyncio()
    async def test_connect_without_ib_async(self, gateway: GatewayConnection):
        """Missing ib_async raises clear error."""
        # Ensure ib_async is not available
        with patch.dict(sys.modules, {"ib_async": None}):
            with pytest.raises(MarketConnectionError, match="ib_async not installed"):
                await gateway.connect()


class TestGatewayDisconnect:
    """Test disconnection."""

    @pytest.mark.asyncio()
    async def test_disconnect(self, gateway: GatewayConnection):
        mock_ib = MagicMock()
        gateway._ib = mock_ib
        gateway._status.connected = True

        await gateway.disconnect()
        assert gateway.status.connected is False
        mock_ib.disconnect.assert_called_once()

    @pytest.mark.asyncio()
    async def test_disconnect_when_not_connected(self, gateway: GatewayConnection):
        """Disconnect is safe when not connected."""
        await gateway.disconnect()
        assert gateway.status.connected is False


class TestGatewayEnsureConnected:
    """Test auto-reconnection."""

    @pytest.mark.asyncio()
    async def test_ensure_reconnects_when_disconnected(self, gateway: GatewayConnection):
        mock_ib = MagicMock()
        mock_ib.connectAsync = AsyncMock()
        mock_ib.isConnected.return_value = True
        mock_ib.managedAccounts.return_value = ["DU123"]

        mock_ib_module = MagicMock()
        mock_ib_module.IB.return_value = mock_ib

        gateway._ib = MagicMock()
        gateway._ib.isConnected.return_value = False  # Simulate dropped connection

        with patch.dict(sys.modules, {"ib_async": mock_ib_module}):
            await gateway.ensure_connected()
            assert gateway.status.connected is True


class TestGatewayIBProperty:
    """Test the .ib property access guard."""

    def test_ib_raises_when_not_connected(self, gateway: GatewayConnection):
        with pytest.raises(MarketConnectionError, match="Not connected"):
            _ = gateway.ib

    def test_ib_returns_instance_when_connected(self, gateway: GatewayConnection):
        mock_ib = MagicMock()
        mock_ib.isConnected.return_value = True
        gateway._ib = mock_ib

        assert gateway.ib is mock_ib
