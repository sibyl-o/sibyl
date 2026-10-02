"""
Kalshi WebSocket client for real-time market data and user notifications.

Connects to Kalshi's WebSocket API with RSA-PSS auth and subscribes to:
  - ticker:          Price/volume updates for watched markets
  - orderbook_delta: Order book snapshots + incremental deltas
  - fill:            User fill notifications (authenticated)

The client maintains local order book state from snapshots + deltas and
invokes callbacks when data arrives.

Usage:
    from sibyl.exchanges.kalshi.websocket import KalshiWebSocket
    from sibyl.exchanges.kalshi.auth import KalshiAuth

    auth = KalshiAuth.from_env()
    ws = KalshiWebSocket(auth=auth)

    ws.on_ticker = lambda md: print(f"Ticker: {md}")
    ws.on_fill = lambda fill: print(f"Fill: {fill}")

    await ws.connect()
    await ws.subscribe_tickers(["KXNFL-26-SPREAD-KC-BUF-3.5"])
    await ws.run_forever()
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

import websockets
import websockets.asyncio.client

from sibyl.exchanges.kalshi.auth import KalshiAuth
from sibyl.exchanges.kalshi.schemas import (
    KalshiPayloadError,
    book_from_levels,
    dollars_to_cents,
    fp_count,
    parse_fill,
    parse_ticker_message,
    snapshot_levels,
)
from sibyl.markets.base import Fill, MarketData, OrderBook

logger = logging.getLogger(__name__)

PROD_WS_URL = "wss://api.elections.kalshi.com/trade-api/ws/v2"
DEMO_WS_URL = "wss://demo-api.kalshi.co/trade-api/ws/v2"

#: The ``use_yes_price`` every orderbook subscribe sends, pinned rather than left to the
#: venue default. False is today's documented default: NO-side snapshot and delta levels
#: in NO-leg pricing, which LocalOrderBook converts to a YES ask as 100 - p. Kalshi will
#: flip the default to true and later remove the flag (dates TBA, asyncapi.yaml); the
#: book branches on the convention it was subscribed under, so flipping this is a one-line
#: change that cannot double-invert NO prices (#2473).
USE_YES_PRICE = False


# ---------------------------------------------------------------------------
# Local orderbook state
# ---------------------------------------------------------------------------


@dataclass
class LocalOrderBook:
    """Maintains local order book state from snapshots + deltas.

    Kalshi sends:
      1. orderbook_snapshot on subscribe (full book)
      2. orderbook_delta for incremental updates (price + quantity change)

    Each message has a `seq` number. If we detect a gap, we need to
    re-subscribe to get a fresh snapshot.
    """

    contract_id: str
    # {price_cents: exact count} for YES bids and NO bids, NO prices in the convention the
    # subscription named (use_yes_price). Counts stay exact Decimals here (the venue's
    # counts are fractional) and floor to whole contracts only in to_orderbook().
    yes_levels: dict[int, Decimal] = field(default_factory=dict)
    no_levels: dict[int, Decimal] = field(default_factory=dict)
    last_seq: int = 0
    use_yes_price: bool = USE_YES_PRICE

    def apply_snapshot(self, ob: OrderBook, seq: int) -> None:
        """Replace local state with a full snapshot given as a parsed OrderBook."""
        yes = {lv.price_cents: Decimal(lv.quantity) for lv in ob.yes_bids}
        # Our yes_asks back to NO bids, in this book's NO-side convention.
        no = {
            (lv.price_cents if self.use_yes_price else 100 - lv.price_cents): Decimal(lv.quantity)
            for lv in ob.yes_asks
        }
        self.apply_snapshot_levels(yes, no, seq)

    def apply_snapshot_levels(
        self, yes: dict[int, Decimal], no: dict[int, Decimal], seq: int
    ) -> None:
        """Replace local state with a snapshot's exact levels (schemas.snapshot_levels)."""
        self.yes_levels = dict(yes)
        self.no_levels = dict(no)
        self.last_seq = seq

    def apply_delta(self, msg: dict, seq: int) -> bool:
        """Apply an incremental delta. Returns False if seq gap detected.

        Reads ``price_dollars``, ``delta_fp`` and ``side``, all required by the spec; a
        delta missing one raises KalshiPayloadError before any state changes.
        """
        side = msg.get("side")
        if side not in ("yes", "no"):
            raise KalshiPayloadError(f"orderbook_delta: side {side!r} is not yes/no")
        price = dollars_to_cents(msg.get("price_dollars"), field="price_dollars")
        delta = fp_count(msg.get("delta_fp"), field="delta_fp")

        if seq != self.last_seq + 1 and self.last_seq > 0:
            logger.warning(
                "Seq gap for %s: expected %d, got %d",
                self.contract_id,
                self.last_seq + 1,
                seq,
            )
            return False

        self.last_seq = seq

        levels = self.yes_levels if side == "yes" else self.no_levels

        current = levels.get(price, Decimal(0))
        new_qty = current + delta

        if new_qty <= 0:
            levels.pop(price, None)
        else:
            levels[price] = new_qty

        return True

    def to_orderbook(self) -> OrderBook:
        """Convert local state to an OrderBook dataclass (the shared level conversion)."""
        return book_from_levels(
            self.contract_id,
            self.yes_levels,
            self.no_levels,
            no_side_in_yes_price=self.use_yes_price,
        )


# ---------------------------------------------------------------------------
# WebSocket client
# ---------------------------------------------------------------------------


class KalshiWebSocket:
    """Kalshi WebSocket client with auto-reconnect and local orderbook state.

    Callbacks:
        on_ticker:    Called with MarketData when a ticker update arrives.
        on_orderbook: Called with OrderBook when the book changes.
        on_fill:      Called with Fill when a user fill arrives.
        on_disconnect: Called with no args when the connection drops.
    """

    def __init__(
        self,
        auth: KalshiAuth,
        demo: bool = False,
        reconnect_delay_seconds: float = 5.0,
        max_reconnect_attempts: int = 10,
    ):
        self._auth = auth
        self._ws_url = DEMO_WS_URL if demo else PROD_WS_URL
        self._reconnect_delay = reconnect_delay_seconds
        self._max_reconnects = max_reconnect_attempts

        self._ws: websockets.asyncio.client.ClientConnection | None = None
        self._running = False
        self._msg_id = 0
        self._subscriptions: dict[int, dict] = {}  # sid → subscription info

        # Local orderbook state per contract
        self._orderbooks: dict[str, LocalOrderBook] = {}

        # Background tasks that must not be garbage collected
        self._pending_tasks: set[asyncio.Task] = set()

        # Tickers we're subscribed to
        self._ticker_markets: list[str] = []
        self._orderbook_markets: list[str] = []
        self._subscribed_fills: bool = False

        # Callbacks
        self.on_ticker: Callable[[MarketData], None] | None = None
        self.on_orderbook: Callable[[OrderBook], None] | None = None
        self.on_fill: Callable[[Fill], None] | None = None
        self.on_disconnect: Callable[[], None] | None = None

    # -------------------------------------------------------------------
    # Connection lifecycle
    # -------------------------------------------------------------------

    async def connect(self) -> None:
        """Connect to the Kalshi WebSocket with RSA auth."""
        headers = self._auth.sign_websocket(ws_path="/trade-api/ws/v2")

        self._ws = await websockets.asyncio.client.connect(
            self._ws_url,
            additional_headers=headers,
            ping_interval=20,
            ping_timeout=10,
        )
        self._running = True
        logger.info("Connected to Kalshi WebSocket (%s)", self._ws_url)

    async def disconnect(self) -> None:
        """Gracefully close the WebSocket connection."""
        self._running = False
        if self._ws:
            await self._ws.close()
            self._ws = None
        logger.info("Disconnected from Kalshi WebSocket")

    async def run_forever(self) -> None:
        """Process messages with auto-reconnect on failure."""
        reconnect_count = 0

        while self._running:
            try:
                if self._ws is None:
                    await self.connect()
                    # Resubscribe after reconnect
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
                logger.error("Max reconnect attempts (%d) exceeded", self._max_reconnects)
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

    async def subscribe_tickers(self, market_tickers: list[str]) -> None:
        """Subscribe to ticker (price/volume) updates for given markets."""
        self._ticker_markets = list(set(self._ticker_markets + market_tickers))
        await self._send_subscribe("ticker", market_tickers)

    async def subscribe_orderbooks(self, market_tickers: list[str]) -> None:
        """Subscribe to orderbook snapshots + deltas for given markets."""
        self._orderbook_markets = list(set(self._orderbook_markets + market_tickers))
        for ticker in market_tickers:
            if ticker not in self._orderbooks:
                self._orderbooks[ticker] = LocalOrderBook(
                    contract_id=ticker, use_yes_price=USE_YES_PRICE
                )
        await self._send_subscribe("orderbook_delta", market_tickers)

    async def subscribe_fills(self) -> None:
        """Subscribe to user fill notifications (authenticated channel)."""
        self._subscribed_fills = True
        await self._send_subscribe("fill")

    async def _send_subscribe(self, channel: str, market_tickers: list[str] | None = None) -> None:
        """Send a subscribe command."""
        if not self._ws:
            logger.warning("Cannot subscribe — not connected")
            return

        self._msg_id += 1
        msg: dict = {
            "id": self._msg_id,
            "cmd": "subscribe",
            "params": {"channels": [channel]},
        }
        if market_tickers:
            msg["params"]["market_tickers"] = market_tickers
        if channel == "orderbook_delta":
            # "Orderbook channel only": pin the NO-side price convention (USE_YES_PRICE).
            msg["params"]["use_yes_price"] = USE_YES_PRICE

        await self._ws.send(json.dumps(msg))
        logger.debug("Subscribed to %s (markets=%s)", channel, market_tickers)

    async def _resubscribe(self) -> None:
        """Resubscribe to all channels after reconnect."""
        if self._ticker_markets:
            await self.subscribe_tickers(self._ticker_markets)
        if self._orderbook_markets:
            await self.subscribe_orderbooks(self._orderbook_markets)
        if self._subscribed_fills:
            await self.subscribe_fills()

    # -------------------------------------------------------------------
    # Message handling
    # -------------------------------------------------------------------

    def _handle_message(self, raw: str | bytes) -> None:
        """Route incoming WebSocket messages to handlers."""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Invalid JSON from WebSocket: %s", raw[:100])
            return

        msg_type = data.get("type", "")
        msg = data.get("msg", {})
        sid = data.get("sid", 0)
        seq = data.get("seq", 0)

        if msg_type == "subscribed":
            self._subscriptions[msg.get("sid", sid)] = msg
            logger.debug("Subscription confirmed: %s (sid=%d)", msg.get("channel", "?"), sid)
            return

        if msg_type == "error":
            logger.error("WebSocket error (code=%s): %s", data.get("code"), data.get("msg"))
            return

        try:
            if msg_type in ("ticker", "ticker_v2"):
                self._handle_ticker(msg)
            elif msg_type == "orderbook_snapshot":
                self._handle_orderbook_snapshot(msg, seq)
            elif msg_type == "orderbook_delta":
                self._handle_orderbook_delta(msg, seq)
            elif msg_type == "fill":
                self._handle_fill(msg)
        except KalshiPayloadError as exc:
            # One malformed frame must not end the receive loop (a raise here reconnects),
            # and must not leave a book that silently disagrees with the venue: the
            # ticker's book is dropped until the next snapshot.
            ticker = msg.get("market_ticker", "") if isinstance(msg, dict) else ""
            logger.error("Kalshi WS %s frame unreadable (%s): %s", msg_type, ticker, exc)
            if msg_type in ("orderbook_snapshot", "orderbook_delta"):
                self._orderbooks.pop(ticker, None)

    def _handle_ticker(self, msg: dict) -> None:
        """Process a ticker update message."""
        if self.on_ticker:
            md = parse_ticker_message(msg)
            self.on_ticker(md)

    def _handle_orderbook_snapshot(self, msg: dict, seq: int) -> None:
        """Process a full orderbook snapshot."""
        ticker = msg.get("market_ticker")
        if not ticker:
            raise KalshiPayloadError("orderbook_snapshot: no market_ticker")
        yes, no = snapshot_levels(msg)
        if ticker not in self._orderbooks:
            self._orderbooks[ticker] = LocalOrderBook(
                contract_id=ticker, use_yes_price=USE_YES_PRICE
            )
        self._orderbooks[ticker].apply_snapshot_levels(yes, no, seq)

        if self.on_orderbook:
            self.on_orderbook(self._orderbooks[ticker].to_orderbook())

    def _handle_orderbook_delta(self, msg: dict, seq: int) -> None:
        """Process an incremental orderbook delta."""
        ticker = msg.get("market_ticker", "")
        local = self._orderbooks.get(ticker)
        if local is None:
            logger.warning("Delta for unknown ticker %s, ignoring", ticker)
            return

        ok = local.apply_delta(msg, seq)
        if not ok:
            # Seq gap — need fresh snapshot. Resubscribe triggers one.
            logger.warning("Seq gap for %s — resubscribing for fresh snapshot", ticker)
            task = asyncio.create_task(self.subscribe_orderbooks([ticker]))
            self._pending_tasks.add(task)
            task.add_done_callback(self._pending_tasks.discard)
            return

        if self.on_orderbook:
            self.on_orderbook(local.to_orderbook())

    def _handle_fill(self, msg: dict) -> None:
        """Process a user fill notification."""
        if self.on_fill:
            fill = parse_fill(msg)
            self.on_fill(fill)

    # -------------------------------------------------------------------
    # State access
    # -------------------------------------------------------------------

    def get_orderbook(self, contract_id: str) -> OrderBook | None:
        """Get the locally-maintained orderbook for a contract."""
        local = self._orderbooks.get(contract_id)
        return local.to_orderbook() if local else None

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self._running
