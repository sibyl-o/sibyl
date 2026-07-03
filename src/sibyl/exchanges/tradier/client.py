"""
Tradier MarketClient implementation for equity + option trading.

Implements the MarketClient ABC for the Tradier brokerage. Handles bearer-token
authentication, rate limiting, retry/backoff, and Tradier's single/list/"null"
response normalization. Supports both sandbox (paper) and production via the
same code path — only the base host differs (see ``TradierAuth``).

Design notes:
    - All monetary values are converted to cents internally (Sibyl convention).
    - ``place_order`` handles EQUITY orders (the MarketClient ``Order`` dataclass
      carries a single BUY/SELL side, which maps cleanly to an equity order).
      Single-leg OPTION orders need open/close semantics the generic ``Order``
      lacks, so they go through :meth:`place_option_order`.
    - Order bodies are form-encoded (``application/x-www-form-urlencoded``), not
      JSON — this is a Tradier requirement.
    - Beyond the ABC, Tradier's options strength is exposed via
      :meth:`get_option_chain` / :meth:`get_option_expirations` (greeks
      included) and :meth:`get_account_summary` (margin reconciliation).

Usage:
    from sibyl.exchanges.tradier.auth import TradierAuth
    from sibyl.exchanges.tradier.client import TradierClient

    auth = TradierAuth.from_env()
    client = TradierClient(auth=auth)
    balance = await client.get_balance_cents()
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

import httpx

from sibyl.exchanges.tradier.auth import TradierAuth
from sibyl.exchanges.tradier.schemas import (
    TradierBalances,
    TradierOrder,
    TradierPosition,
    TradierQuote,
    _items,
    is_occ_option_symbol,
)
from sibyl.markets.base import (
    AccountSummary,
    Contract,
    ContractNotFoundError,
    ContractType,
    Fill,
    InsufficientBalanceError,
    MarketClient,
    MarketConnectionError,
    MarketData,
    MarketError,
    Order,
    OrderBook,
    OrderBookLevel,
    OrderRejectedError,
    OrderStatus,
    OrderType,
    Position,
    RateLimitError,
    Side,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_RETRIES = 3
INITIAL_BACKOFF_MS = 200

# Tradier rate limits are generous (market data ~120/min, trading ~60/min).
# Stay conservative to avoid 429s under bursty Festina execution.
DEFAULT_RATE_PER_SEC = 2

_TAG_ALLOWED_RE = re.compile(r"[^A-Za-z0-9-]")

# ---------------------------------------------------------------------------
# Status mapping
# ---------------------------------------------------------------------------

_TRADIER_STATUS_MAP: dict[str, OrderStatus] = {
    "ok": OrderStatus.PENDING,  # returned by POST on successful acceptance
    "pending": OrderStatus.PENDING,
    "open": OrderStatus.OPEN,
    "partially_filled": OrderStatus.PARTIAL,
    "filled": OrderStatus.FILLED,
    "calculated": OrderStatus.PENDING,
    "expired": OrderStatus.CANCELLED,
    "canceled": OrderStatus.CANCELLED,
    "cancelled": OrderStatus.CANCELLED,
    "rejected": OrderStatus.REJECTED,
    "error": OrderStatus.REJECTED,
}


def _map_status(status: str) -> OrderStatus:
    """Map a Tradier order status string to Sibyl's OrderStatus enum."""
    return _TRADIER_STATUS_MAP.get(status.lower(), OrderStatus.PENDING)


def _side_to_tradier(side: Side) -> str:
    """Convert Sibyl Side to a Tradier equity side string."""
    if side in (Side.BUY, Side.YES):
        return "buy"
    return "sell"


def _tradier_to_side(side: str) -> Side:
    """Convert a Tradier side string to Sibyl Side (BUY for any *buy* variant)."""
    return Side.BUY if side.lower().startswith("buy") else Side.SELL


def _sanitize_tag(order_id: str) -> str:
    """Tradier order tags allow only [A-Za-z0-9-] and max 255 chars."""
    return _TAG_ALLOWED_RE.sub("-", order_id)[:255]


# ---------------------------------------------------------------------------
# Token bucket (same pattern as the Alpaca/Kalshi clients)
# ---------------------------------------------------------------------------


class _TokenBucket:
    """Token bucket rate limiter (asyncio-safe)."""

    def __init__(self, rate: float, capacity: int | None = None):
        self.rate = rate
        self.capacity = capacity or int(rate) or 1
        self._tokens = float(self.capacity)
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_refill
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
        self._last_refill = now

    async def acquire(self, tokens: int = 1) -> None:
        while True:
            async with self._lock:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                deficit = tokens - self._tokens
                wait = deficit / self.rate
            await asyncio.sleep(wait)


class TradierClient(MarketClient):
    """MarketClient implementation backed by the Tradier REST API."""

    def __init__(
        self,
        auth: TradierAuth,
        max_retries: int = MAX_RETRIES,
        timeout_seconds: float = 30.0,
    ):
        self._auth = auth
        self._max_retries = max_retries
        self._timeout_seconds = timeout_seconds

        self._limiter = _TokenBucket(DEFAULT_RATE_PER_SEC)

        # Lazy-initialized httpx client (protected by an asyncio.Lock).
        self._http: httpx.AsyncClient | None = None
        self._http_lock = asyncio.Lock()

        # Local bookkeeping Tradier does not persist for us.
        self._order_strategies: dict[str, str] = {}
        # client order_id (tag) -> Tradier numeric exchange id
        self._client_to_exchange: dict[str, str] = {}

        logger.info(
            "TradierClient initialized (sandbox=%s, base=%s, account=%s)",
            auth.sandbox,
            auth.base_url,
            auth.account_id,
        )

    async def _client(self) -> httpx.AsyncClient:
        """Lazy-init the httpx client."""
        if self._http is None:
            async with self._http_lock:
                if self._http is None:
                    self._http = httpx.AsyncClient(
                        base_url=self._auth.base_url,
                        headers=self._auth.headers(),
                        timeout=httpx.Timeout(self._timeout_seconds),
                        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                    )
        return self._http

    @property
    def _account_path(self) -> str:
        return f"/accounts/{self._auth.account_id}"

    # -------------------------------------------------------------------
    # Internal HTTP helpers
    # -------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        data: dict | None = None,
    ) -> dict:
        """Make an authenticated request with rate limiting + retry.

        ``params`` -> query string (GET); ``data`` -> form-encoded body (POST,
        as Tradier requires). Returns the parsed JSON object (``{}`` for 204).
        """
        await self._limiter.acquire()
        client = await self._client()

        for attempt in range(self._max_retries + 1):
            try:
                response = await client.request(method, path, params=params, data=data)
            except httpx.ConnectError as e:
                if attempt < self._max_retries:
                    backoff = self._backoff_ms(attempt)
                    logger.warning(
                        "Connection error (attempt %d), retrying in %dms: %s",
                        attempt + 1,
                        backoff,
                        e,
                    )
                    await asyncio.sleep(backoff / 1000)
                    continue
                raise MarketConnectionError(
                    f"Failed to connect after {self._max_retries + 1} attempts: {e}",
                ) from e
            except httpx.TimeoutException as e:
                if attempt < self._max_retries:
                    backoff = self._backoff_ms(attempt)
                    logger.warning("Timeout (attempt %d), retrying in %dms", attempt + 1, backoff)
                    await asyncio.sleep(backoff / 1000)
                    continue
                raise MarketConnectionError(f"Request timed out: {e}") from e

            if response.status_code == 429:
                if attempt < self._max_retries:
                    backoff = self._backoff_ms(attempt, base_ms=1000)
                    logger.warning(
                        "Rate limited (attempt %d), backing off %dms", attempt + 1, backoff
                    )
                    await asyncio.sleep(backoff / 1000)
                    continue
                raise RateLimitError(retry_after_ms=1000)

            if response.status_code >= 500:
                if attempt < self._max_retries:
                    backoff = self._backoff_ms(attempt)
                    logger.warning(
                        "Server error %d (attempt %d), retrying in %dms",
                        response.status_code,
                        attempt + 1,
                        backoff,
                    )
                    await asyncio.sleep(backoff / 1000)
                    continue
                raise MarketError(f"Server error {response.status_code}: {response.text}")

            if response.status_code == 401:
                raise MarketError("Tradier auth failed (401) — check TRADIER_ACCESS_TOKEN")

            if response.status_code == 404:
                raise ContractNotFoundError(f"Not found: {path}")

            if response.status_code in (400, 422):
                msg = self._extract_error(response)
                if "insufficient" in msg.lower() or "buying power" in msg.lower():
                    raise InsufficientBalanceError(msg)
                raise OrderRejectedError(msg)

            if response.status_code == 403:
                raise OrderRejectedError(self._extract_error(response))

            if response.status_code in (200, 201, 204):
                if response.status_code == 204 or not response.content:
                    return {}
                body = response.json()
                # A 200 can still carry a body-level error (Tradier fault shape).
                if isinstance(body, dict) and ("errors" in body or "fault" in body):
                    raise OrderRejectedError(self._extract_error(response))
                return body if isinstance(body, dict) else {"result": body}

            raise MarketError(f"Unexpected status {response.status_code}: {response.text}")

        raise MarketError("Exhausted retries")

    @staticmethod
    def _extract_error(response: httpx.Response) -> str:
        """Pull a human message out of Tradier's error shapes.

        Tradier returns errors as ``{"errors": {"error": "msg" | ["msg", ...]}}``
        or, for gateway faults, ``{"fault": {"faultstring": "..."}}``.
        """
        try:
            body = response.json()
        except (ValueError, httpx.DecodingError):
            return response.text or f"HTTP {response.status_code}"
        if isinstance(body, dict):
            errors = body.get("errors")
            if isinstance(errors, dict):
                err = errors.get("error")
                if isinstance(err, list):
                    return "; ".join(str(e) for e in err)
                if err:
                    return str(err)
            fault = body.get("fault")
            if isinstance(fault, dict) and fault.get("faultstring"):
                return str(fault["faultstring"])
        return response.text or f"HTTP {response.status_code}"

    def _backoff_ms(self, attempt: int, base_ms: int | None = None) -> int:
        """Exponential backoff with jitter."""
        import random

        base = base_ms or INITIAL_BACKOFF_MS
        delay = base * (2**attempt)
        jitter = random.randint(0, delay // 2)
        return int(delay + jitter)

    # -------------------------------------------------------------------
    # MarketClient ABC -- Orders
    # -------------------------------------------------------------------

    async def place_order(self, order: Order) -> Order:
        """Submit an EQUITY limit order to Tradier.

        The generic ``Order`` carries a single BUY/SELL side and a limit price,
        which maps to a Tradier ``class=equity`` order. For OPTION orders (which
        need open/close semantics) use :meth:`place_option_order`.

        Returns the order with ``exchange_order_id`` and updated ``status``.
        """
        if is_occ_option_symbol(order.contract_id):
            raise OrderRejectedError(
                f"{order.contract_id} is an option symbol; use place_option_order() "
                "so open/close side is explicit"
            )

        self._order_strategies[order.order_id] = order.strategy
        tag = _sanitize_tag(order.order_id)

        body = {
            "class": "equity",
            "symbol": order.contract_id,
            "side": _side_to_tradier(order.side),
            "quantity": str(order.quantity),
            "type": "limit",
            "duration": "day",
            "price": f"{order.price_cents / 100.0:.2f}",
            "tag": tag,
        }

        data = await self._request("POST", f"{self._account_path}/orders", data=body)
        resp = data.get("order", {}) if isinstance(data, dict) else {}
        exchange_id = str(resp.get("id", ""))

        order.exchange_order_id = exchange_id
        order.status = _map_status(str(resp.get("status", "ok")))
        if exchange_id:
            self._client_to_exchange[order.order_id] = exchange_id
        return order

    async def place_option_order(
        self,
        option_symbol: str,
        side: str,
        quantity: int,
        price_cents: int,
        *,
        order_type: str = "limit",
        duration: str = "day",
        order_id: str = "",
        strategy: str = "",
    ) -> Order:
        """Submit a single-leg OPTION order.

        Args:
            option_symbol: OCC option symbol (e.g. "AAPL260702C00110000").
            side: Tradier option side — one of buy_to_open / buy_to_close /
                sell_to_open / sell_to_close.
            quantity: number of contracts (each = 100 shares).
            price_cents: limit price per contract-share in cents (ignored for
                market orders).
            order_type: "market" | "limit" (default limit).
            duration: "day" | "gtc" | "pre" | "post".
            order_id: optional Sibyl client id (becomes the Tradier tag).
            strategy: optional strategy label (tracked locally).
        """
        from sibyl.exchanges.tradier.schemas import occ_underlying

        allowed = {"buy_to_open", "buy_to_close", "sell_to_open", "sell_to_close"}
        if side not in allowed:
            raise OrderRejectedError(f"option side must be one of {sorted(allowed)}, got {side!r}")

        tag = _sanitize_tag(order_id) if order_id else ""
        if order_id:
            self._order_strategies[order_id] = strategy

        body: dict[str, str] = {
            "class": "option",
            "symbol": occ_underlying(option_symbol),
            "option_symbol": option_symbol,
            "side": side,
            "quantity": str(quantity),
            "type": order_type,
            "duration": duration,
        }
        if order_type in ("limit", "stop_limit"):
            body["price"] = f"{price_cents / 100.0:.2f}"
        if tag:
            body["tag"] = tag

        data = await self._request("POST", f"{self._account_path}/orders", data=body)
        resp = data.get("order", {}) if isinstance(data, dict) else {}
        exchange_id = str(resp.get("id", ""))
        if order_id and exchange_id:
            self._client_to_exchange[order_id] = exchange_id

        return Order(
            order_id=order_id or exchange_id,
            contract_id=option_symbol,
            side=_tradier_to_side(side),
            price_cents=max(1, price_cents),
            quantity=quantity,
            order_type=OrderType.LIMIT,
            status=_map_status(str(resp.get("status", "ok"))),
            strategy=strategy,
            exchange_order_id=exchange_id,
        )

    async def cancel_order(self, order_id: str) -> Order:
        """Cancel a resting order. Accepts a Tradier numeric id or a Sibyl tag."""
        exchange_id = self._resolve_exchange_id(order_id)
        await self._request("DELETE", f"{self._account_path}/orders/{exchange_id}")
        return await self.get_order(order_id)

    async def get_order(self, order_id: str) -> Order:
        """Get the current state of an order (by Tradier id or Sibyl tag)."""
        exchange_id = self._resolve_exchange_id(order_id)
        data = await self._request("GET", f"{self._account_path}/orders/{exchange_id}")
        to = TradierOrder.from_api(data.get("order", {}) if isinstance(data, dict) else {})
        return self._to_sibyl_order(to, fallback_client_id=order_id)

    def _resolve_exchange_id(self, order_id: str) -> str:
        """Map a Sibyl client order id (tag) to the Tradier numeric id.

        Numeric ids pass through; known tags resolve via the local map; unknown
        non-numeric ids are returned as-is (Tradier will 404 → ContractNotFound).
        """
        if order_id.isdigit():
            return order_id
        return self._client_to_exchange.get(order_id, order_id)

    def _to_sibyl_order(self, to: TradierOrder, *, fallback_client_id: str = "") -> Order:
        """Convert a parsed TradierOrder into a Sibyl Order."""
        price_cents = 0
        if to.limit_price is not None:
            price_cents = int(round(to.limit_price * 100))
        elif to.avg_fill_price is not None:
            price_cents = int(round(to.avg_fill_price * 100))
        price_cents = max(1, price_cents)  # Order validation requires >= 1

        avg_fill = int(round(to.avg_fill_price * 100)) if to.avg_fill_price is not None else 0
        client_id = to.tag or fallback_client_id or to.id
        strategy = self._order_strategies.get(client_id, self._order_strategies.get(to.id, ""))

        return Order(
            order_id=client_id,
            contract_id=to.instrument_symbol,
            side=_tradier_to_side(to.side),
            price_cents=price_cents,
            quantity=max(1, int(to.quantity)),
            order_type=OrderType.LIMIT,
            status=_map_status(to.status),
            filled_quantity=int(to.filled_quantity),
            avg_fill_price_cents=avg_fill,
            strategy=strategy,
            exchange_order_id=to.id,
        )

    async def cancel_all_orders(self, contract_id: str | None = None) -> int:
        """Cancel all open orders, optionally filtered by contract. Returns count."""
        data = await self._request("GET", f"{self._account_path}/orders")
        cancelled = 0
        for item in _items(data, "orders", "order"):
            to = TradierOrder.from_api(item)
            if _map_status(to.status) not in (
                OrderStatus.OPEN,
                OrderStatus.PARTIAL,
                OrderStatus.PENDING,
            ):
                continue
            if contract_id and to.instrument_symbol != contract_id:
                continue
            try:
                await self._request("DELETE", f"{self._account_path}/orders/{to.id}")
                cancelled += 1
            except MarketError:
                logger.warning("cancel_all: failed to cancel order %s", to.id)
        return cancelled

    # -------------------------------------------------------------------
    # MarketClient ABC -- Portfolio
    # -------------------------------------------------------------------

    async def get_positions(self) -> list[Position]:
        """Get all open positions, routing options to us_option (×100 multiplier)."""
        data = await self._request("GET", f"{self._account_path}/positions")

        positions: list[Position] = []
        for item in _items(data, "positions", "position"):
            tp = TradierPosition.from_api(item)
            qty_int = int(round(abs(tp.quantity)))
            if qty_int < 1:
                continue

            is_option = is_occ_option_symbol(tp.symbol)
            side = Side.BUY if tp.quantity > 0 else Side.SELL
            asset_class = "us_option" if is_option else "us_equity"
            domain = "options" if is_option else "equities"
            multiplier = 100 if is_option else 1

            positions.append(
                Position(
                    contract_id=tp.symbol,
                    side=side,
                    quantity=qty_int,
                    avg_entry_cents=tp.avg_entry_cents,
                    domain=domain,
                    asset_class=asset_class,
                    multiplier=multiplier,
                    # Tradier's positions endpoint returns no live mark; leave
                    # unmarked rather than fabricate one (base.py C1 guidance).
                    current_price_cents=None,
                )
            )
        return positions

    async def get_balance_cents(self) -> int:
        """Get account total equity in cents."""
        data = await self._request("GET", f"{self._account_path}/balances")
        return TradierBalances.from_api(data).total_equity_cents

    async def get_account_summary(self) -> AccountSummary:
        """Return a broker account snapshot (bonus over the ABC; margin recon)."""
        data = await self._request("GET", f"{self._account_path}/balances")
        b = TradierBalances.from_api(data)
        return AccountSummary(
            total_equity_cents=b.total_equity_cents,
            available_cents=b.buying_power_cents,
            initial_margin_used_cents=0,
            maintenance_margin_used_cents=0,
            open_pnl_cents=b.open_pnl_cents,
            realized_pnl_today_cents=0,
        )

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        """Derive fills from filled/partially-filled orders (no dedicated endpoint)."""
        data = await self._request("GET", f"{self._account_path}/orders")
        fills: list[Fill] = []
        for item in _items(data, "orders", "order"):
            to = TradierOrder.from_api(item)
            if order_id and order_id not in (to.id, to.tag):
                continue
            filled = int(to.filled_quantity)
            if filled <= 0:
                continue
            fill_price = int(round((to.avg_fill_price or 0) * 100))
            fills.append(
                Fill(
                    fill_id=f"{to.id}-fill",
                    order_id=to.id,
                    contract_id=to.instrument_symbol,
                    side=_tradier_to_side(to.side),
                    price_cents=fill_price,
                    quantity=filled,
                    fee_cents=0,
                )
            )
        return fills

    # -------------------------------------------------------------------
    # MarketClient ABC -- Market data
    # -------------------------------------------------------------------

    async def _quote(self, symbol: str, *, greeks: bool = False) -> TradierQuote:
        """Fetch a single quote (raises ContractNotFoundError if absent)."""
        params = {"symbols": symbol, "greeks": "true" if greeks else "false"}
        data = await self._request("GET", "/markets/quotes", params=params)
        rows = _items(data, "quotes", "quote")
        if not rows:
            raise ContractNotFoundError(f"No quote for {symbol}")
        return TradierQuote.from_api(rows[0])

    async def get_orderbook(self, contract_id: str) -> OrderBook:
        """Single-level order book synthesized from the NBBO quote."""
        q = await self._quote(contract_id)
        bids: list[OrderBookLevel] = []
        asks: list[OrderBookLevel] = []
        if q.bid > 0:
            bids.append(OrderBookLevel(price_cents=int(round(q.bid * 100)), quantity=q.bid_size))
        if q.ask > 0:
            asks.append(OrderBookLevel(price_cents=int(round(q.ask * 100)), quantity=q.ask_size))
        return OrderBook(contract_id=contract_id, yes_bids=bids, yes_asks=asks)

    async def get_market_data(self, contract_id: str) -> MarketData:
        """Latest market data snapshot for a symbol (equity or OCC option)."""
        q = await self._quote(contract_id, greeks=is_occ_option_symbol(contract_id))
        bid_cents = int(round(q.bid * 100))
        ask_cents = int(round(q.ask * 100))
        last_cents = int(round(q.last * 100)) if q.last else (bid_cents + ask_cents) // 2
        return MarketData(
            contract_id=contract_id,
            last_price_cents=last_cents,
            yes_bid_cents=bid_cents,
            yes_ask_cents=ask_cents,
            volume_24h=q.volume,
            open_interest=q.open_interest,
        )

    async def get_contract(self, contract_id: str) -> Contract:
        """Contract metadata derived from the quote."""
        q = await self._quote(contract_id)
        type_map = {
            "stock": (ContractType.EQUITY, "us_equity", "equities"),
            "etf": (ContractType.ETF, "etf", "equities"),
            "option": (ContractType.EQUITY_OPTION, "us_option", "options"),
            "index": (ContractType.CUSTOM, "index", "equities"),
        }
        contract_type, asset_class, domain = type_map.get(
            q.quote_type, (ContractType.EQUITY, "us_equity", "equities")
        )
        return Contract(
            contract_id=contract_id,
            event_id=q.underlying or contract_id,
            title=q.description or contract_id,
            contract_type=contract_type,
            domain=domain,
            asset_class=asset_class,
            strike=q.strike or None,
            last_price_cents=int(round(q.last * 100)),
            volume=q.volume,
            open_interest=q.open_interest,
        )

    # -------------------------------------------------------------------
    # Tradier extras -- options + history (beyond the MarketClient ABC)
    # -------------------------------------------------------------------

    async def get_option_expirations(self, symbol: str) -> list[str]:
        """List option expiration dates (ISO strings) for an underlying."""
        data = await self._request("GET", "/markets/options/expirations", params={"symbol": symbol})
        exp = data.get("expirations")
        if not isinstance(exp, dict):
            return []
        dates = exp.get("date")
        if isinstance(dates, list):
            return [str(d) for d in dates]
        return [str(dates)] if dates else []

    async def get_option_chain(
        self, symbol: str, expiration: str, *, greeks: bool = True
    ) -> list[TradierQuote]:
        """Fetch the option chain for one expiration (greeks included by default)."""
        params = {"symbol": symbol, "expiration": expiration, "greeks": str(greeks).lower()}
        data = await self._request("GET", "/markets/options/chains", params=params)
        return [TradierQuote.from_api(row) for row in _items(data, "options", "option")]

    async def get_history(
        self,
        symbol: str,
        *,
        interval: str = "daily",
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict]:
        """Historical OHLCV bars. ``interval`` = daily|weekly|monthly; dates ISO."""
        params: dict[str, str] = {"symbol": symbol, "interval": interval}
        if start:
            params["start"] = start
        if end:
            params["end"] = end
        data = await self._request("GET", "/markets/history", params=params)
        hist = data.get("history")
        if not isinstance(hist, dict):
            return []
        day = hist.get("day")
        if isinstance(day, list):
            return day
        return [day] if isinstance(day, dict) else []

    # -------------------------------------------------------------------
    # Lifecycle + diagnostics
    # -------------------------------------------------------------------

    async def close(self) -> None:
        """Close the httpx client connection."""
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    @property
    def is_sandbox(self) -> bool:
        """True if using the sandbox (paper) endpoint."""
        return self._auth.sandbox

    @property
    def base_url(self) -> str:
        """API base URL."""
        return self._auth.base_url
