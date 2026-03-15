"""
Kraken crypto spot REST client.

Implements the MarketClient ABC for Kraken. Handles HMAC-SHA512
authentication, nonce management, rate limiting, retries, and
response parsing.

All monetary values in cents (Kraken decimal dollars × 100).
Contract IDs are Kraken trading pairs (e.g., "XXBTZUSD", "XETHZUSD").

Usage:
    from sibyl.exchanges.kraken.client import KrakenClient
    from sibyl.exchanges.kraken.auth import KrakenAuth

    auth = KrakenAuth.from_env()
    client = KrakenClient(auth=auth)

    balance = await client.get_balance_cents()
    order = await client.place_order(order)
"""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.parse
from dataclasses import dataclass

import httpx

from sibyl.exchanges.kraken.auth import BASE_URL, KrakenAuth
from sibyl.exchanges.kraken.schemas import (
    build_add_order_body,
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

# Kraken rate limits are tier-based; conservative defaults for Starter tier.
# Public endpoints: ~1 req/sec, Private: counter-based (max 15, decay 1/sec)
DEFAULT_PUBLIC_RATE = 1  # requests per second
DEFAULT_PRIVATE_RATE = 5  # requests per second (conservative)

MAX_RETRIES = 3
INITIAL_BACKOFF_MS = 200


# ---------------------------------------------------------------------------
# Token bucket rate limiter (same pattern as Kalshi/Alpaca)
# ---------------------------------------------------------------------------


class _TokenBucket:
    """Token bucket rate limiter.

    Uses an asyncio.Lock to prevent concurrent acquires from going negative.
    """

    def __init__(self, rate: float, capacity: int | None = None):
        self.rate = rate
        self.capacity = capacity or int(rate * 3)  # 3-second burst
        self._tokens = float(self.capacity)
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: int = 1) -> None:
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
class KrakenClientConfig:
    """Configuration for the Kraken REST client."""

    public_rate_per_sec: int = DEFAULT_PUBLIC_RATE
    private_rate_per_sec: int = DEFAULT_PRIVATE_RATE
    max_retries: int = MAX_RETRIES
    initial_backoff_ms: int = INITIAL_BACKOFF_MS
    timeout_seconds: float = 30.0


# ---------------------------------------------------------------------------
# KrakenClient
# ---------------------------------------------------------------------------


class KrakenClient(MarketClient):
    """Kraken REST API client implementing the MarketClient interface.

    Features:
        - HMAC-SHA512 authenticated private requests
        - Nonce-based replay protection
        - Token bucket rate limiting (separate public/private)
        - Exponential backoff retry on errors
        - Dollar-to-cents price conversion (same as Alpaca)
    """

    def __init__(
        self,
        auth: KrakenAuth,
        config: KrakenClientConfig | None = None,
    ):
        self._auth = auth
        self._config = config or KrakenClientConfig()

        # Rate limiters
        self._public_limiter = _TokenBucket(self._config.public_rate_per_sec)
        self._private_limiter = _TokenBucket(self._config.private_rate_per_sec)

        # httpx async client
        self._http = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=httpx.Timeout(self._config.timeout_seconds),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )

        # Track order strategy names
        self._order_strategies: dict[str, str] = {}

        logger.info("KrakenClient initialized (base=%s)", BASE_URL)

    async def close(self) -> None:
        """Close the HTTP client connection pool."""
        await self._http.aclose()

    # -------------------------------------------------------------------
    # Internal HTTP helpers
    # -------------------------------------------------------------------

    async def _public_request(
        self,
        path: str,
        params: dict | None = None,
    ) -> dict:
        """Make a public (unauthenticated) GET request."""
        await self._public_limiter.acquire()

        url = f"/0/public{path}"
        for attempt in range(self._config.max_retries + 1):
            try:
                response = await self._http.get(url, params=params)
            except (httpx.ConnectError, httpx.TimeoutException) as e:
                if attempt < self._config.max_retries:
                    backoff = self._backoff_ms(attempt)
                    logger.warning(
                        "Public request error (attempt %d): %s",
                        attempt + 1,
                        e,
                    )
                    await asyncio.sleep(backoff / 1000)
                    continue
                raise MarketConnectionError(str(e)) from e

            # Check HTTP status before parsing JSON body
            if response.status_code >= 400:
                if response.status_code == 429:
                    if attempt < self._config.max_retries:
                        await asyncio.sleep(self._backoff_ms(attempt, 1000) / 1000)
                        continue
                    raise RateLimitError(retry_after_ms=2000)
                if response.status_code >= 500:
                    if attempt < self._config.max_retries:
                        await asyncio.sleep(self._backoff_ms(attempt) / 1000)
                        continue
                    raise MarketError(
                        f"HTTP {response.status_code}: {response.text}"
                    )
                raise MarketError(
                    f"HTTP {response.status_code}: {response.text}"
                )

            data = response.json()
            errors = data.get("error", [])
            if errors:
                error_msg = "; ".join(errors)
                if any("Rate limit" in e for e in errors):
                    if attempt < self._config.max_retries:
                        await asyncio.sleep(self._backoff_ms(attempt, 1000) / 1000)
                        continue
                    raise RateLimitError(retry_after_ms=2000)
                if any("Unknown asset pair" in e for e in errors):
                    raise ContractNotFoundError(error_msg)
                raise MarketError(error_msg)

            return data.get("result", {})  # type: ignore[no-any-return]

        raise MarketError("Exhausted retries")

    async def _private_request(
        self,
        path: str,
        data: dict | None = None,
    ) -> dict:
        """Make a private (authenticated) POST request."""
        await self._private_limiter.acquire()

        url_path = f"/0/private{path}"

        for attempt in range(self._config.max_retries + 1):
            # Generate fresh nonce per attempt — Kraken requires strictly increasing nonces
            nonce = KrakenAuth.generate_nonce()
            post_data: dict[str, str] = {"nonce": str(nonce)}
            if data:
                post_data.update(data)
            encoded = urllib.parse.urlencode(post_data)
            headers = self._auth.sign(url_path, nonce, encoded)
            headers["Content-Type"] = "application/x-www-form-urlencoded"

            try:
                response = await self._http.post(
                    url_path,
                    content=encoded,
                    headers=headers,
                )
            except (httpx.ConnectError, httpx.TimeoutException) as e:
                if attempt < self._config.max_retries:
                    backoff = self._backoff_ms(attempt)
                    logger.warning(
                        "Private request error (attempt %d): %s",
                        attempt + 1,
                        e,
                    )
                    await asyncio.sleep(backoff / 1000)
                    continue
                raise MarketConnectionError(str(e)) from e

            # Check HTTP status before parsing JSON body
            if response.status_code >= 400:
                if response.status_code == 429:
                    if attempt < self._config.max_retries:
                        await asyncio.sleep(self._backoff_ms(attempt, 1000) / 1000)
                        continue
                    raise RateLimitError(retry_after_ms=2000)
                if response.status_code >= 500:
                    if attempt < self._config.max_retries:
                        await asyncio.sleep(self._backoff_ms(attempt) / 1000)
                        continue
                    raise MarketError(
                        f"HTTP {response.status_code}: {response.text}"
                    )
                raise MarketError(
                    f"HTTP {response.status_code}: {response.text}"
                )

            resp_data = response.json()
            errors = resp_data.get("error", [])
            if errors:
                error_msg = "; ".join(errors)
                if any("Rate limit" in e for e in errors):
                    if attempt < self._config.max_retries:
                        await asyncio.sleep(self._backoff_ms(attempt, 1000) / 1000)
                        continue
                    raise RateLimitError(retry_after_ms=2000)
                if any("Insufficient" in e for e in errors):
                    raise InsufficientBalanceError(error_msg)
                if any("Invalid" in e or "Unknown" in e for e in errors):
                    raise OrderRejectedError(error_msg)
                raise MarketError(error_msg)

            return resp_data.get("result", {})  # type: ignore[no-any-return]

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
        """Submit a limit order to Kraken."""
        self._order_strategies[order.order_id] = order.strategy

        body = build_add_order_body(order, pair=order.contract_id)
        result = await self._private_request("/AddOrder", data=body)

        # Kraken returns: {"descr": {"order": "..."}, "txid": ["TXID-..."]}
        txids = result.get("txid", [])
        txid = txids[0] if txids else order.order_id

        return Order(
            order_id=order.order_id,
            contract_id=order.contract_id,
            side=order.side,
            price_cents=order.price_cents,
            quantity=order.quantity,
            order_type=order.order_type,
            status=OrderStatus.OPEN,
            strategy=order.strategy,
            exchange_order_id=txid,
        )

    async def cancel_order(self, order_id: str) -> Order:
        """Cancel an open order on Kraken."""
        await self._private_request("/CancelOrder", data={"txid": order_id})

        return Order(
            order_id=order_id,
            contract_id="",
            side=Side.BUY,
            price_cents=1,
            quantity=1,
            status=OrderStatus.CANCELLED,
            exchange_order_id=order_id,
        )

    async def get_order(self, order_id: str) -> Order:
        """Get current state of an order."""
        result = await self._private_request(
            "/QueryOrders",
            data={"txid": order_id},
        )
        if order_id not in result:
            raise ContractNotFoundError(f"Order {order_id} not found")

        strategy = self._order_strategies.get(order_id, "")
        return parse_order(order_id, result[order_id], strategy=strategy)

    # -------------------------------------------------------------------
    # MarketClient ABC — Account
    # -------------------------------------------------------------------

    async def get_positions(self) -> list[Position]:
        """Get all open positions (margin positions on Kraken)."""
        result = await self._private_request("/OpenPositions")
        return [parse_position(pos.get("pair", pid), pos) for pid, pos in result.items()]

    async def get_balance_cents(self) -> int:
        """Get USD equivalent balance in cents.

        Reads the ZUSD (or USD) balance from Kraken's Balance endpoint.
        """
        result = await self._private_request("/Balance")

        # Kraken uses ZUSD for fiat USD, but also accepts USD
        usd_str = result.get("ZUSD", result.get("USD", "0"))
        return round(float(usd_str) * 100)

    # -------------------------------------------------------------------
    # MarketClient ABC — Market data
    # -------------------------------------------------------------------

    async def get_orderbook(self, contract_id: str) -> OrderBook:
        """Get order book for a trading pair."""
        result = await self._public_request(
            "/Depth",
            params={"pair": contract_id, "count": 25},
        )
        # Result is keyed by the pair name (may differ from input)
        book_data = next(iter(result.values())) if result else {}
        return parse_orderbook(contract_id, book_data)

    async def get_market_data(self, contract_id: str) -> MarketData:
        """Get ticker data for a trading pair."""
        result = await self._public_request(
            "/Ticker",
            params={"pair": contract_id},
        )
        ticker_data = next(iter(result.values())) if result else {}
        return parse_market_data(contract_id, ticker_data)

    async def get_contract(self, contract_id: str) -> Contract:
        """Get asset pair info."""
        result = await self._public_request(
            "/AssetPairs",
            params={"pair": contract_id},
        )
        if not result:
            raise ContractNotFoundError(f"Pair {contract_id} not found")
        pair_key = next(iter(result))
        return parse_contract(pair_key, result[pair_key])

    # -------------------------------------------------------------------
    # MarketClient ABC — Fills
    # -------------------------------------------------------------------

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        """Get trade history with pagination, optionally filtered by order.

        Kraken paginates via the ``ofs`` (offset) parameter. We loop until
        an empty page is returned.
        """
        all_trades: dict[str, dict] = {}
        ofs = 0

        while True:
            result = await self._private_request(
                "/TradesHistory", data={"ofs": str(ofs)}
            )
            trades = result.get("trades", {})
            if not trades:
                break
            all_trades.update(trades)
            ofs += len(trades)

        fills = []
        for tid, trade_data in all_trades.items():
            if order_id and trade_data.get("ordertxid") != order_id:
                continue
            fills.append(parse_fill(tid, trade_data))

        return fills

    async def cancel_all_orders(self, contract_id: str | None = None) -> int:
        """Cancel all open orders. Kraken supports bulk cancel."""
        result = await self._private_request("/CancelAll")
        return int(result.get("count", 0))
