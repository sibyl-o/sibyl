"""
Polymarket WebSocket client for real-time market data.

Connects to Polymarket's WebSocket API and subscribes to:
  - market:    Price/volume updates for watched tokens
  - book:      Order book snapshots + delta updates
  - user:      User order/fill notifications (authenticated)

The client maintains local order book state from snapshots + deltas and
invokes callbacks when data arrives.

Usage:
    from sibyl.exchanges.polymarket.websocket import PolymarketWebSocket

    ws = PolymarketWebSocket()

    ws.on_ticker = lambda md: print(f"Ticker: {md}")
    ws.on_orderbook = lambda ob: print(f"Book: {ob}")

    await ws.connect()
    await ws.subscribe_tickers(["token-id-abc"])
    await ws.run_forever()
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import websockets
import websockets.asyncio.client

from sibyl.exchanges.polymarket.schemas import (
    _dollars_to_cents,
    parse_fill,
    parse_ticker_message,
)
from sibyl.markets.base import Fill, MarketData, OrderBook, OrderBookLevel

logger = logging.getLogger(__name__)

WS_BASE_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


# ---------------------------------------------------------------------------
# Local orderbook state
# ---------------------------------------------------------------------------


@dataclass
class LocalOrderBook:
    """Maintains local order book state from snapshots + price_change deltas.

    Polymarket sends:
      1. Full book snapshot on subscribe
      2. price_change events for incremental updates
    """

    contract_id: str
    # {price_cents: quantity} for bids and asks
    bid_levels: dict[int, int] = field(default_factory=dict)
    ask_levels: dict[int, int] = field(default_factory=dict)
    last_update: float = 0.0

    def apply_snapshot(self, ob: OrderBook) -> None:
        """Replace local state with a full snapshot."""
        self.bid_levels.clear()
        self.ask_levels.clear()

        for level in ob.yes_bids:
            self.bid_levels[level.price_cents] = level.quantity

        for level in ob.yes_asks:
            self.ask_levels[level.price_cents] = level.quantity

        self.last_update = time.monotonic()

    def apply_delta(self, side: str, price_cents: int, new_size: int) -> None:
        """Apply an incremental update (set new size at price level)."""
        levels = self.bid_levels if side == "BUY" else self.ask_levels

        if new_size <= 0:
            levels.pop(price_cents, None)
        else:
            levels[price_cents] = new_size

        self.last_update = time.monotonic()

    def to_orderbook(self) -> OrderBook:
        """Convert local state to an OrderBook dataclass."""
        yes_bids = [
            OrderBookLevel(price_cents=p, quantity=q)
            for p, q in sorted(self.bid_levels.items(), reverse=True)
            if q > 0
        ]

        yes_asks = [
            OrderBookLevel(price_cents=p, quantity=q)
            for p, q in sorted(self.ask_levels.items())
            if q > 0
        ]

        return OrderBook(
            contract_id=self.contract_id,
            yes_bids=yes_bids,
            yes_asks=yes_asks,
        )


# ---------------------------------------------------------------------------
# WebSocket client
# ---------------------------------------------------------------------------


class PolymarketWebSocket:
    """Polymarket WebSocket client with auto-reconnect and local orderbook state.

    Callbacks:
        on_ticker:    Called with MarketData when a price update arrives.
        on_orderbook: Called with OrderBook when the book changes.
        on_fill:      Called with Fill when a user fill arrives.
        on_disconnect: Called with no args when the connection drops.
    """

    def __init__(
        self,
        ws_url: str = WS_BASE_URL,
        reconnect_delay_seconds: float = 5.0,
        max_reconnect_attempts: int = 10,
    ):
        self._ws_url = ws_url
        self._reconnect_delay = reconnect_delay_seconds
        self._max_reconnects = max_reconnect_attempts

        self._ws: websockets.asyncio.client.ClientConnection | None = None
        self._running = False

        # Local orderbook state per token
        self._orderbooks: dict[str, LocalOrderBook] = {}

        # Tokens we're subscribed to
        self._ticker_tokens: list[str] = []
        self._orderbook_tokens: list[str] = []

        # Callbacks
        self.on_ticker: Callable[[MarketData], None] | None = None
        self.on_orderbook: Callable[[OrderBook], None] | None = None
        self.on_fill: Callable[[Fill], None] | None = None
        self.on_disconnect: Callable[[], None] | None = None

    # -------------------------------------------------------------------
    # Connection lifecycle
    # -------------------------------------------------------------------

    async def connect(self) -> None:
        """Connect to the Polymarket WebSocket."""
        self._ws = await websockets.asyncio.client.connect(
            self._ws_url,
            ping_interval=10,
            ping_timeout=5,
        )
        self._running = True
        logger.info("Connected to Polymarket WebSocket (%s)", self._ws_url)

    async def disconnect(self) -> None:
        """Gracefully close the WebSocket connection."""
        self._running = False
        if self._ws:
            await self._ws.close()
            self._ws = None
        logger.info("Disconnected from Polymarket WebSocket")

    async def run_forever(self) -> None:
        """Process messages with auto-reconnect on failure."""
        reconnect_count = 0

        while self._running:
            try:
                if self._ws is None:
                    await self.connect()
                    await self._resubscribe()
                    reconnect_count = 0

                if self._ws is None:
                    raise RuntimeError("WebSocket connection failed")
                async for raw_msg in self._ws:
                    if not self._running:
                        break
                    self._handle_message(raw_msg)

            except websockets.exceptions.ConnectionClosed as e:
                logger.warning("WebSocket closed: %s", e)
            except Exception as e:
                logger.error("WebSocket error: %s", e)

            if not self._running:
                break

            # Reconnect logic
            self._ws = None
            reconnect_count += 1

            if reconnect_count > self._max_reconnects:
                logger.error(
                    "Max reconnect attempts (%d) exceeded",
                    self._max_reconnects,
                )
                self._running = False
                break

            if self.on_disconnect:
                self.on_disconnect()

            logger.info(
                "Reconnecting in %.1fs (attempt %d/%d)",
                self._reconnect_delay,
                reconnect_count,
                self._max_reconnects,
            )
            await asyncio.sleep(self._reconnect_delay)

    # -------------------------------------------------------------------
    # Subscriptions
    # -------------------------------------------------------------------

    async def subscribe_tickers(self, token_ids: list[str]) -> None:
        """Subscribe to price updates for given tokens."""
        self._ticker_tokens = list(set(self._ticker_tokens + token_ids))
        await self._send(
            {
                "type": "subscribe",
                "channel": "market",
                "assets_id": token_ids,
            }
        )
        logger.debug("Subscribed to tickers: %s", token_ids)

    async def subscribe_orderbooks(self, token_ids: list[str]) -> None:
        """Subscribe to orderbook updates for given tokens."""
        self._orderbook_tokens = list(set(self._orderbook_tokens + token_ids))
        for token_id in token_ids:
            if token_id not in self._orderbooks:
                self._orderbooks[token_id] = LocalOrderBook(contract_id=token_id)
        await self._send(
            {
                "type": "subscribe",
                "channel": "book",
                "assets_id": token_ids,
            }
        )
        logger.debug("Subscribed to orderbooks: %s", token_ids)

    async def _send(self, msg: dict) -> None:
        """Send a JSON message over the WebSocket."""
        if not self._ws:
            logger.warning("Cannot send — not connected")
            return
        await self._ws.send(json.dumps(msg))

    async def _resubscribe(self) -> None:
        """Resubscribe to all channels after reconnect.

        If the connection is dead by the time we resubscribe, raises
        ConnectionError to trigger the reconnect loop in run_forever().
        """
        if not self._ws:
            raise ConnectionError("Cannot resubscribe — connection lost before resubscription")

        try:
            if self._ticker_tokens:
                await self.subscribe_tickers(self._ticker_tokens)
            if self._orderbook_tokens:
                await self.subscribe_orderbooks(self._orderbook_tokens)
        except Exception as e:
            logger.warning("Resubscription failed: %s", e)
            raise ConnectionError(f"Resubscription failed: {e}") from e

    # -------------------------------------------------------------------
    # Message handling
    # -------------------------------------------------------------------

    def _handle_message(self, raw: str | bytes) -> None:
        """Route incoming WebSocket messages to handlers."""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Invalid JSON from WebSocket: %s", str(raw)[:100])
            return

        msg_type = data.get("type", data.get("event_type", ""))

        if msg_type == "price_change":
            self._handle_price_change(data)
        elif msg_type in ("book", "book_snapshot"):
            self._handle_book_snapshot(data)
        elif msg_type == "book_delta":
            self._handle_book_delta(data)
        elif msg_type == "trade":
            self._handle_trade(data)
        elif msg_type == "subscribed":
            logger.debug("Subscription confirmed: %s", data.get("channel", "?"))
        elif msg_type == "error":
            logger.error("WebSocket error: %s", data.get("message", data))

    def _handle_price_change(self, data: dict) -> None:
        """Process a price/ticker update."""
        if self.on_ticker:
            md = parse_ticker_message(data)
            self.on_ticker(md)

        # Also update local orderbook if we have one
        token_id = data.get("asset_id", data.get("token_id", ""))
        local = self._orderbooks.get(token_id)
        if local:
            side = data.get("side", "BUY")
            price_cents = _dollars_to_cents(data.get("price", 0))
            new_size = int(float(data.get("size", 0)))
            local.apply_delta(side, price_cents, new_size)

            if self.on_orderbook:
                self.on_orderbook(local.to_orderbook())

    def _handle_book_snapshot(self, data: dict) -> None:
        """Process a full orderbook snapshot."""
        token_id = data.get("asset_id", data.get("market", ""))
        if token_id not in self._orderbooks:
            self._orderbooks[token_id] = LocalOrderBook(contract_id=token_id)

        # Parse the snapshot
        bids = data.get("bids", [])
        asks = data.get("asks", [])

        ob = OrderBook(
            contract_id=token_id,
            yes_bids=[
                OrderBookLevel(
                    price_cents=_dollars_to_cents(b.get("price", 0)),
                    quantity=int(float(b.get("size", 0))),
                )
                for b in bids
                if float(b.get("size", 0)) > 0
            ],
            yes_asks=[
                OrderBookLevel(
                    price_cents=_dollars_to_cents(a.get("price", 0)),
                    quantity=int(float(a.get("size", 0))),
                )
                for a in asks
                if float(a.get("size", 0)) > 0
            ],
        )

        self._orderbooks[token_id].apply_snapshot(ob)

        if self.on_orderbook:
            self.on_orderbook(self._orderbooks[token_id].to_orderbook())

    def _handle_book_delta(self, data: dict) -> None:
        """Process an incremental orderbook delta."""
        token_id = data.get("asset_id", data.get("market", ""))
        local = self._orderbooks.get(token_id)
        if local is None:
            logger.warning("Delta for unknown token %s, ignoring", token_id)
            return

        changes = data.get("changes", [data])
        for change in changes:
            side = change.get("side", "BUY")
            price_cents = _dollars_to_cents(change.get("price", 0))
            new_size = int(float(change.get("size", 0)))
            local.apply_delta(side, price_cents, new_size)

        if self.on_orderbook:
            self.on_orderbook(local.to_orderbook())

    def _handle_trade(self, data: dict) -> None:
        """Process a trade notification."""
        if self.on_fill:
            fill = parse_fill(data)
            self.on_fill(fill)

    # -------------------------------------------------------------------
    # State access
    # -------------------------------------------------------------------

    def get_orderbook(self, token_id: str) -> OrderBook | None:
        """Get the locally-maintained orderbook for a token."""
        local = self._orderbooks.get(token_id)
        return local.to_orderbook() if local else None

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self._running
