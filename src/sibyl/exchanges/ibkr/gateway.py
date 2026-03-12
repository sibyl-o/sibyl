"""
IB Gateway lifecycle management.

Manages the connection to IB Gateway/TWS, including connection/disconnection,
health checks, and reconnection logic. The Gateway handles authentication
after a manual login; we only need to maintain the socket connection.

Usage:
    from sibyl.exchanges.ibkr.gateway import GatewayConnection

    conn = GatewayConnection(auth)
    await conn.connect()
    ib = conn.ib  # ib_async.IB instance
    await conn.disconnect()
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sibyl.exchanges.ibkr.auth import IBKRAuth
from sibyl.markets.base import ConnectionError as MarketConnectionError

logger = logging.getLogger(__name__)


@dataclass
class GatewayStatus:
    """Current status of the IB Gateway connection."""

    connected: bool = False
    last_connected_at: datetime | None = None
    last_error: str = ""
    reconnect_count: int = 0
    account_id: str = ""


class GatewayConnection:
    """Manages the lifecycle of an IB Gateway/TWS connection.

    Wraps ``ib_async.IB`` with connection management, health checks,
    and automatic reconnection.
    """

    def __init__(
        self,
        auth: IBKRAuth,
        *,
        max_reconnect_attempts: int = 5,
        reconnect_delay_seconds: float = 5.0,
    ):
        self._auth = auth
        self._max_reconnect = max_reconnect_attempts
        self._reconnect_delay = reconnect_delay_seconds
        self._status = GatewayStatus()
        self._ib: object | None = None  # ib_async.IB instance (lazy import)

    @property
    def status(self) -> GatewayStatus:
        return self._status

    @property
    def is_connected(self) -> bool:
        if self._ib is None:
            return False
        return getattr(self._ib, "isConnected", lambda: False)()

    @property
    def ib(self) -> object:
        """The underlying ib_async.IB instance.

        Raises ConnectionError if not connected.
        """
        if self._ib is None or not self.is_connected:
            raise MarketConnectionError("Not connected to IB Gateway")
        return self._ib

    async def connect(self) -> None:
        """Connect to IB Gateway/TWS.

        Raises MarketConnectionError if connection fails after retries.
        """
        try:
            from ib_async import IB
        except ImportError as e:
            raise MarketConnectionError(
                "ib_async not installed. Install with: pip install ib_async"
            ) from e

        self._ib = IB()

        for attempt in range(self._max_reconnect + 1):
            try:
                await self._ib.connectAsync(  # type: ignore[union-attr]
                    host=self._auth.host,
                    port=self._auth.port,
                    clientId=self._auth.client_id,
                    timeout=self._auth.timeout_seconds,
                )
                self._status.connected = True
                self._status.last_connected_at = datetime.now(UTC)

                # Get account ID
                accounts = self._ib.managedAccounts()  # type: ignore[union-attr]
                if accounts:
                    self._status.account_id = accounts[0]

                logger.info(
                    "Connected to IB Gateway at %s:%d (account=%s, paper=%s)",
                    self._auth.host,
                    self._auth.port,
                    self._status.account_id,
                    self._auth.paper,
                )
                return

            except Exception as e:
                self._status.last_error = str(e)
                self._status.reconnect_count += 1
                if attempt < self._max_reconnect:
                    logger.warning(
                        "IB Gateway connection failed (attempt %d/%d): %s",
                        attempt + 1,
                        self._max_reconnect + 1,
                        e,
                    )
                    await asyncio.sleep(self._reconnect_delay)
                else:
                    self._status.connected = False
                    raise MarketConnectionError(
                        f"Failed to connect to IB Gateway after "
                        f"{self._max_reconnect + 1} attempts: {e}"
                    ) from e

    async def disconnect(self) -> None:
        """Disconnect from IB Gateway/TWS."""
        if self._ib is not None:
            try:
                self._ib.disconnect()  # type: ignore[attr-defined]
            except Exception:
                logger.debug("Error during disconnect", exc_info=True)
            self._status.connected = False
            logger.info("Disconnected from IB Gateway")

    async def ensure_connected(self) -> None:
        """Reconnect if the connection has dropped."""
        if not self.is_connected:
            logger.warning("IB Gateway connection lost, reconnecting...")
            await self.connect()
