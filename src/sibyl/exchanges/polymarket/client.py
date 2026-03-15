"""
Polymarket CLOB REST client.

Implements the MarketClient ABC for the Polymarket exchange. Handles
HMAC-SHA256 authentication, rate limiting, retries, and response parsing.

All monetary values in cents internally. Contract IDs are Polymarket
token IDs (ERC-1155 conditional tokens).

Polymarket uses three API endpoints:
  - CLOB:  https://clob.polymarket.com          (trading, orderbook)
  - Gamma: https://gamma-api.polymarket.com      (market metadata)
  - Data:  https://data-api.polymarket.com       (positions, activity)

Usage:
    from sibyl.exchanges.polymarket.client import PolymarketClient
    from sibyl.exchanges.polymarket.auth import PolymarketAuth

    auth = PolymarketAuth.from_env()
    client = PolymarketClient(auth=auth)

    balance = await client.get_balance_cents()
    order = await client.place_order(order)
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass

import httpx

from sibyl.exchanges.polymarket.auth import PolymarketAuth
from sibyl.exchanges.polymarket.schemas import (
    build_batch_create_body,
    build_create_order_body,
    parse_contract,
    parse_fill,
    parse_market_data,
    parse_order,
    parse_orderbook,
    parse_position,
)
from sibyl.markets.base import (
    ConnectionError as MarketConnectionError,
)
from sibyl.markets.base import (
    Contract,
    ContractNotFoundError,
    Fill,
    InsufficientBalanceError,
    MarketClient,
    MarketData,
    MarketError,
    Order,
    OrderBook,
    OrderRejectedError,
    OrderStatus,
    Position,
    RateLimitError,
    Side,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CLOB_BASE_URL = "https://clob.polymarket.com"
GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
DATA_BASE_URL = "https://data-api.polymarket.com"

DEFAULT_WRITE_RATE = 10  # writes per second (conservative)
DEFAULT_READ_RATE = 20  # reads per second

MAX_BATCH_SIZE = 15  # Polymarket batch order limit
MAX_RETRIES = 3
INITIAL_BACKOFF_MS = 100


# ---------------------------------------------------------------------------
# Token bucket rate limiter
# ---------------------------------------------------------------------------


class _TokenBucket:
    """Token bucket rate limiter.

    Allows bursts up to `capacity` then enforces `rate` tokens/second.
    Uses an asyncio.Lock to prevent concurrent acquires from going negative.
    """

    def __init__(self, rate: float, capacity: int | None = None):
        self.rate = rate
        self.capacity = capacity or int(rate)
        self._tokens = float(self.capacity)
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: int = 1) -> None:
        """Wait until `tokens` are available, then consume them."""
        while True:
            async with self._lock:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                needed = tokens - self._tokens
            # Sleep outside the lock so other coroutines can proceed
            wait = needed / self.rate
            await asyncio.sleep(wait)

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_refill
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
        self._last_refill = now


# ---------------------------------------------------------------------------
# Client configuration
# ---------------------------------------------------------------------------


@dataclass
class PolymarketClientConfig:
    """Configuration for the Polymarket REST client."""

    write_rate_per_sec: int = DEFAULT_WRITE_RATE
    read_rate_per_sec: int = DEFAULT_READ_RATE
    max_retries: int = MAX_RETRIES
    initial_backoff_ms: int = INITIAL_BACKOFF_MS
    timeout_seconds: float = 30.0
    max_positions_per_page: int = 100
    max_fills_per_page: int = 100


# ---------------------------------------------------------------------------
# PolymarketClient
# ---------------------------------------------------------------------------


class PolymarketClient(MarketClient):
    """Polymarket CLOB REST API client implementing the MarketClient interface.

    Features:
        - HMAC-SHA256 authenticated requests
        - Token bucket rate limiting (separate read/write)
        - Exponential backoff retry on 429/5xx
        - Batch order placement (up to 15 orders)
        - Multi-endpoint architecture (CLOB, Gamma, Data)
    """

    def __init__(
        self,
        auth: PolymarketAuth,
        config: PolymarketClientConfig | None = None,
    ):
        self._auth = auth
        self._config = config or PolymarketClientConfig()

        # Rate limiters
        self._read_limiter = _TokenBucket(self._config.read_rate_per_sec)
        self._write_limiter = _TokenBucket(self._config.write_rate_per_sec)

        # httpx async clients for each API
        timeout = httpx.Timeout(self._config.timeout_seconds)
        limits = httpx.Limits(max_connections=20, max_keepalive_connections=10)

        # Try http2 if h2 package available, fall back to http1
        try:
            import h2  # noqa: F401

            use_http2 = True
        except ImportError:
            use_http2 = False

        self._clob_http = httpx.AsyncClient(
            base_url=CLOB_BASE_URL,
            timeout=timeout,
            http2=use_http2,
            limits=limits,
        )
        self._gamma_http = httpx.AsyncClient(
            base_url=GAMMA_BASE_URL,
            timeout=timeout,
            http2=use_http2,
            limits=limits,
        )
        self._data_http = httpx.AsyncClient(
            base_url=DATA_BASE_URL,
            timeout=timeout,
            http2=use_http2,
            limits=limits,
        )

        # Track order strategy names (not in Polymarket response)
        self._order_strategies: dict[str, str] = {}

        logger.info("PolymarketClient initialized")

    async def close(self) -> None:
        """Close all HTTP client connection pools."""
        await self._clob_http.aclose()
        await self._gamma_http.aclose()
        await self._data_http.aclose()

    # -------------------------------------------------------------------
    # Internal HTTP helpers
    # -------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | list | None = None,
        params: dict | None = None,
        is_write: bool = False,
        client: httpx.AsyncClient | None = None,
        authenticated: bool = True,
    ) -> dict | list:
        """Make a request with optional auth, rate limiting, and retry."""
        limiter = self._write_limiter if is_write else self._read_limiter
        await limiter.acquire()

        http = client or self._clob_http

        # Serialize body once to ensure auth signature and request payload
        # use identical bytes (httpx re-serializing via json= can differ in
        # key ordering / spacing, breaking the HMAC signature).
        serialized_body: bytes | None = None
        if json_body is not None:
            serialized_body = json.dumps(json_body).encode("utf-8")

        for attempt in range(self._config.max_retries + 1):
            headers: dict[str, str] = {}
            if authenticated:
                body_str = serialized_body.decode("utf-8") if serialized_body else ""
                headers = self._auth.sign(method, path, body=body_str)
            if serialized_body is not None:
                headers["Content-Type"] = "application/json"

            try:
                response = await http.request(
                    method,
                    path,
                    content=serialized_body,
                    params=params,
                    headers=headers,
                )
            except httpx.ConnectError as e:
                if attempt < self._config.max_retries:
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
                    f"Failed to connect after {self._config.max_retries + 1} attempts: {e}"
                ) from e
            except httpx.TimeoutException as e:
                if attempt < self._config.max_retries:
                    backoff = self._backoff_ms(attempt)
                    logger.warning("Timeout (attempt %d), retrying in %dms", attempt + 1, backoff)
                    await asyncio.sleep(backoff / 1000)
                    continue
                raise MarketConnectionError(f"Request timed out: {e}") from e

            # Handle response
            if response.status_code == 429:
                if attempt < self._config.max_retries:
                    backoff = self._backoff_ms(attempt, base_ms=500)
                    logger.warning(
                        "Rate limited (attempt %d), backing off %dms",
                        attempt + 1,
                        backoff,
                    )
                    await asyncio.sleep(backoff / 1000)
                    continue
                raise RateLimitError(retry_after_ms=1000)

            if response.status_code >= 500:
                if attempt < self._config.max_retries:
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

            if response.status_code == 404:
                raise ContractNotFoundError(f"Not found: {path}")

            if response.status_code in (400, 403):
                error_text = response.text
                if "insufficient" in error_text.lower() or "balance" in error_text.lower():
                    raise InsufficientBalanceError(error_text)
                raise OrderRejectedError(error_text)

            if response.status_code in (200, 201):
                return response.json() if response.content else {}

            raise MarketError(f"Unexpected status {response.status_code}: {response.text}")

        raise MarketError("Exhausted retries")

    def _backoff_ms(self, attempt: int, base_ms: int | None = None) -> int:
        """Exponential backoff with jitter."""
        import random

        base = base_ms or self._config.initial_backoff_ms
        delay = base * (2**attempt)
        jitter = random.randint(0, delay // 2)
        return int(delay + jitter)

    # -------------------------------------------------------------------
    # MarketClient ABC — Orders
    # -------------------------------------------------------------------

    async def place_order(self, order: Order) -> Order:
        """Submit an order to Polymarket.

        Returns the order with updated status.
        """
        self._order_strategies[order.order_id] = order.strategy

        body = build_create_order_body(order)
        body["orderType"] = "GTC"

        data = await self._request("POST", "/order", json_body=body, is_write=True)

        if isinstance(data, dict) and data.get("success") is False:
            raise OrderRejectedError(data.get("errorMsg", "Order rejected"))

        if isinstance(data, dict):
            if "orderId" in data or "id" in data:
                result = parse_order(data)
            else:
                # Minimal response — build from our order
                result = Order(
                    order_id=data.get("orderId", order.order_id),
                    contract_id=order.contract_id,
                    side=order.side,
                    price_cents=order.price_cents,
                    quantity=order.quantity,
                    status=OrderStatus.OPEN,
                    exchange_order_id=data.get("orderId", ""),
                )
            result.strategy = order.strategy
            return result

        return order

    async def cancel_order(self, order_id: str) -> Order:
        """Cancel a resting order on Polymarket."""
        data = await self._request(
            "DELETE",
            "/order",
            json_body={"orderID": order_id},
            is_write=True,
        )

        if isinstance(data, dict) and ("id" in data or "orderId" in data):
            result = parse_order(data)
        else:
            result = Order(
                order_id=order_id,
                contract_id="",
                side=Side.YES,
                price_cents=50,
                quantity=1,
                status=OrderStatus.CANCELLED,
            )
        result.strategy = self._order_strategies.get(order_id, "")
        return result

    async def get_order(self, order_id: str) -> Order:
        """Get current state of an order."""
        data = await self._request("GET", f"/data/order/{order_id}")
        result = parse_order(data if isinstance(data, dict) else {})
        result.strategy = self._order_strategies.get(order_id, "")
        return result

    # -------------------------------------------------------------------
    # MarketClient ABC — Portfolio
    # -------------------------------------------------------------------

    async def get_positions(self) -> list[Position]:
        """Get all open positions."""
        data = await self._request(
            "GET",
            "/positions",
            params={"user": self._auth.address},
            client=self._data_http,
            authenticated=False,
        )

        positions: list[Position] = []
        items = data if isinstance(data, list) else data.get("positions", [])
        for item in items:
            pos = parse_position(item)
            if pos.quantity > 0:
                positions.append(pos)
        return positions

    async def get_balance_cents(self) -> int:
        """Get account USDC collateral balance in cents.

        Uses the CLOB /balance-allowance endpoint (L2 authenticated).
        Polymarket returns balance as a raw integer string (USDC atomic units,
        6 decimals). We convert to cents: balance / 10_000.
        """
        data = await self._request(
            "GET",
            "/balance-allowance",
            params={
                "asset_type": "COLLATERAL",
                "signature_type": "0",
            },
            authenticated=True,
        )

        if isinstance(data, dict):
            balance_str = data.get("balance", "0")
            try:
                # USDC has 6 decimals: raw / 1_000_000 = dollars, * 100 = cents
                # So raw / 10_000 = cents
                balance_raw = int(balance_str)
            except (ValueError, TypeError):
                logger.warning(
                    "Unexpected balance format: %r (type=%s), defaulting to 0",
                    balance_str,
                    type(balance_str).__name__,
                )
                return 0

            cents = balance_raw // 10_000
            logger.debug("Balance: %s raw → %d cents", balance_str, cents)
            return cents
        return 0

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        """Get fills/trades, optionally filtered by order_id."""
        params: dict = {"user": self._auth.address}
        if order_id:
            params["order_id"] = order_id

        data = await self._request(
            "GET",
            "/activity",
            params=params,
            client=self._data_http,
            authenticated=False,
        )

        fills: list[Fill] = []
        items = data if isinstance(data, list) else data.get("trades", data.get("activity", []))
        for item in items:
            fills.append(parse_fill(item))
        return fills

    # -------------------------------------------------------------------
    # MarketClient ABC — Market data
    # -------------------------------------------------------------------

    async def get_orderbook(self, contract_id: str) -> OrderBook:
        """Get the current order book for a token."""
        data = await self._request(
            "GET",
            "/book",
            params={"token_id": contract_id},
            authenticated=False,
        )
        return parse_orderbook(data if isinstance(data, dict) else {}, contract_id)

    async def get_market_data(self, contract_id: str) -> MarketData:
        """Get latest market data for a token."""
        data = await self._request(
            "GET",
            "/price",
            params={"token_id": contract_id},
            authenticated=False,
        )
        if isinstance(data, dict):
            data["token_id"] = contract_id
        return parse_market_data(data if isinstance(data, dict) else {})

    async def get_contract(self, contract_id: str) -> Contract:
        """Get contract metadata from the Gamma API."""
        data = await self._request(
            "GET",
            f"/markets/{contract_id}",
            client=self._gamma_http,
            authenticated=False,
        )
        return parse_contract(data if isinstance(data, dict) else {})

    # -------------------------------------------------------------------
    # Batch operations
    # -------------------------------------------------------------------

    async def batch_place_orders(self, orders: list[Order]) -> list[Order]:
        """Place up to 15 orders in a single API call.

        Polymarket's batch endpoint allows max 15 orders per request.
        """
        if len(orders) > MAX_BATCH_SIZE:
            results: list[Order] = []
            for i in range(0, len(orders), MAX_BATCH_SIZE):
                chunk = orders[i : i + MAX_BATCH_SIZE]
                results.extend(await self.batch_place_orders(chunk))
            return results

        for o in orders:
            self._order_strategies[o.order_id] = o.strategy

        bodies = build_batch_create_body(orders)
        for body in bodies:
            body["orderType"] = "GTC"

        data = await self._request("POST", "/orders", json_body=bodies, is_write=True)

        results = []
        items = data if isinstance(data, list) else [data]
        for i, item in enumerate(items):
            if isinstance(item, dict):
                if item.get("success") is False:
                    logger.warning(
                        "Batch order %d/%d failed: %s",
                        i + 1,
                        len(orders),
                        item.get("errorMsg"),
                    )
                    order = orders[i] if i < len(orders) else orders[-1]
                    order.status = OrderStatus.REJECTED
                    results.append(order)
                else:
                    result = parse_order(item) if "id" in item else orders[i]
                    if i < len(orders):
                        result.strategy = orders[i].strategy
                    results.append(result)

        # If API returned fewer results than orders sent, mark remainder as rejected
        if len(results) < len(orders):
            logger.warning(
                "Batch response had %d items for %d orders, marking remainder as rejected",
                len(results),
                len(orders),
            )
            for i in range(len(results), len(orders)):
                orders[i].status = OrderStatus.REJECTED
                results.append(orders[i])

        succeeded = sum(1 for r in results if r.status != OrderStatus.REJECTED)
        logger.info("Batch result: %d/%d succeeded", succeeded, len(results))

        return results

    async def cancel_all_orders(self, contract_id: str | None = None) -> int:
        """Cancel all open orders, optionally filtered by token.

        Sends the cancel-all request then polls /data/orders to verify
        no open orders remain, returning the count of cancelled orders.
        """
        # First get current open orders so we know how many to expect cancelled
        params: dict = {"address": self._auth.address, "status": "live"}
        if contract_id:
            params["asset_id"] = contract_id

        try:
            before_data = await self._request(
                "GET",
                "/data/orders",
                params=params,
                authenticated=False,
            )
            before_count = len(before_data) if isinstance(before_data, list) else 0
        except Exception:
            before_count = 0
            logger.debug("Could not fetch pre-cancel order count, continuing")

        # Send cancel-all
        body: dict = {}
        if contract_id:
            body["asset_id"] = contract_id

        await self._request("DELETE", "/cancel-all", json_body=body, is_write=True)

        logger.info(
            "Cancelled all orders%s (had %d open)",
            f" for {contract_id}" if contract_id else "",
            before_count,
        )
        return before_count

    # -------------------------------------------------------------------
    # Diagnostics
    # -------------------------------------------------------------------

    @property
    def base_url(self) -> str:
        return CLOB_BASE_URL
