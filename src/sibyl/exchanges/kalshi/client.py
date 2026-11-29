"""
Kalshi prediction market REST client.

Implements the MarketClient ABC for the Kalshi exchange. Handles RSA-PSS
authentication, rate limiting, retries, and response parsing.

All monetary values in cents. Contract IDs are Kalshi tickers (e.g., "KXNFL-26-SPREAD-KC-BUF-3.5").

Usage:
    from sibyl.exchanges.kalshi.client import KalshiClient
    from sibyl.exchanges.kalshi.auth import KalshiAuth

    auth = KalshiAuth.from_env()
    client = KalshiClient(auth=auth)

    # Or for demo environment:
    client = KalshiClient(auth=auth, demo=True)

    balance = await client.get_balance_cents()
    order = await client.place_order(order)
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from sibyl.exchanges.kalshi.auth import KalshiAuth
from sibyl.exchanges.kalshi.schemas import (
    KalshiPayloadError,
    build_batch_cancel_body,
    build_batch_create_body,
    build_create_order_body,
    parse_contract,
    parse_event,
    parse_fill,
    parse_market_data,
    parse_market_listing,
    parse_order,
    parse_orderbook,
    parse_position,
)
from sibyl.markets.base import (
    Contract,
    ContractNotFoundError,
    Fill,
    InsufficientBalanceError,
    MarketClient,
    MarketConnectionError,
    MarketData,
    MarketError,
    Order,
    OrderBook,
    OrderRejectedError,
    OrderStateUnknownError,
    OrderStatus,
    Position,
    RateLimitError,
)

logger = logging.getLogger(__name__)


def _order_id_in(obj: object) -> str | None:
    order_id = obj.get("order_id") if isinstance(obj, dict) else None
    return order_id if isinstance(order_id, str) and order_id else None


_ORDER_ID_IN_TEXT = re.compile(r'"order_id"\s*:\s*"([^"\\]+)"')


def _order_id_in_text(text: str) -> str | None:
    """The venue order id in a body that is not JSON, when exactly one is there."""
    found = set(_ORDER_ID_IN_TEXT.findall(text))
    return found.pop() if len(found) == 1 else None


def _write_state_unknown(
    method: str, path: str, why: str, *, exchange_order_id: str | None = None
) -> OrderStateUnknownError:
    return OrderStateUnknownError(
        f"{method} {path}: {why}; the venue may have acted on this write (venue order_id "
        f"{exchange_order_id!r}): reconcile, do not retry",
        exchange_order_id=exchange_order_id,
    )


def _parse_write_response(envelope: object, *, what: str) -> Order:
    """A write's decoded 2xx body -> Order; unreadable -> OrderStateUnknownError.

    ``envelope`` is ``{"order": {...}}`` (a place or cancel response, or a batch item), or,
    with no ``order`` key, the order object itself. The venue accepted the write, so a body
    we cannot parse does NOT mean it failed: the order may be live. Raising a retryable
    MarketError here made the executor re-POST an accepted order (#2473 PR-1, P1). That
    covers the WHOLE body, a null or array envelope included (F2), and an order our model
    refuses (a ValueError such as a 0 count or a price outside 1-99c; R4-1). This error is
    never retried, and carries the venue's order id when the order object has one.
    """
    body = envelope.get("order", envelope) if isinstance(envelope, dict) else envelope
    try:
        if not isinstance(body, dict):
            raise KalshiPayloadError(f"{what}: the response's order is not an object: {body!r}")
        return parse_order(body)
    except ValueError as exc:  # KalshiPayloadError is one; so is the Order model's refusal
        salvaged = _order_id_in(body)
        raise OrderStateUnknownError(
            f"{what}: the venue answered 2xx but its order body could not be read, so the "
            f"order may be live (venue order_id {salvaged!r}); reconcile, do not retry: {exc}",
            exchange_order_id=salvaged,
        ) from exc


def _required_list(data: dict, key: str) -> list:
    """A list the venue's spec requires in a response body; absent or not a list raises."""
    value = data.get(key)
    if not isinstance(value, list):
        raise KalshiPayloadError(f"response has no {key!r} list (keys: {sorted(data)})")
    return value


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROD_BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
DEMO_BASE_URL = "https://demo-api.kalshi.co/trade-api/v2"

# Rate limits (Basic tier)
DEFAULT_WRITE_RATE = 10  # writes per second
DEFAULT_READ_RATE = 20  # reads per second

MAX_BATCH_SIZE = 20  # Kalshi batch order limit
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
class KalshiClientConfig:
    """Configuration for the Kalshi REST client."""

    write_rate_per_sec: int = DEFAULT_WRITE_RATE
    read_rate_per_sec: int = DEFAULT_READ_RATE
    max_retries: int = MAX_RETRIES
    initial_backoff_ms: int = INITIAL_BACKOFF_MS
    timeout_seconds: float = 30.0
    max_positions_per_page: int = 200
    max_fills_per_page: int = 200


# ---------------------------------------------------------------------------
# KalshiClient
# ---------------------------------------------------------------------------


class KalshiClient(MarketClient):
    """Kalshi REST API client implementing the MarketClient interface.

    Features:
        - RSA-PSS authenticated requests
        - Token bucket rate limiting (separate read/write)
        - Exponential backoff retry on 429/5xx
        - Batch order placement (up to 20 orders)
        - Demo mode for testing without real money
    """

    def __init__(
        self,
        auth: KalshiAuth,
        demo: bool = False,
        config: KalshiClientConfig | None = None,
    ):
        self._auth = auth
        self._demo = demo
        self._config = config or KalshiClientConfig()
        self._base_url = DEMO_BASE_URL if demo else PROD_BASE_URL

        # Rate limiters
        self._read_limiter = _TokenBucket(self._config.read_rate_per_sec)
        self._write_limiter = _TokenBucket(self._config.write_rate_per_sec)

        # httpx async client with connection pooling
        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(self._config.timeout_seconds),
            http2=True,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )

        # Track order strategy names (not in Kalshi response)
        self._order_strategies: dict[str, str] = {}

        logger.info(
            "KalshiClient initialized (demo=%s, base=%s)",
            demo,
            self._base_url,
        )

    async def close(self) -> None:
        """Close the HTTP client connection pool."""
        await self._http.aclose()

    # -------------------------------------------------------------------
    # Internal HTTP helpers
    # -------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        params: dict | None = None,
        is_write: bool = False,
    ) -> Any:
        """Make an authenticated request with rate limiting and retry.

        Returns the decoded JSON body, which need not be an object. A write (``is_write``,
        a POST or DELETE that places or cancels) is SENT AT MOST ONCE per call: a timeout,
        another transport failure, a 5xx, a 409 or an unreadable 2xx body may mean the venue
        acted on it, so each raises OrderStateUnknownError instead of re-sending (a re-POST
        409'd as a duplicate and was recorded REJECTED while the order was live; #2473 PR-1,
        F3). A connect error (raised before anything is sent) and a 429 (the venue refused
        before acting) are not that case.
        """
        limiter = self._write_limiter if is_write else self._read_limiter
        await limiter.acquire()

        url = path  # httpx uses base_url prefix

        for attempt in range(self._config.max_retries + 1):
            # Generate fresh auth headers each attempt (timestamp changes)
            full_path = f"/trade-api/v2{path}"
            headers = self._auth.sign(method, full_path)
            if json_body is not None:
                headers["Content-Type"] = "application/json"

            try:
                response = await self._http.request(
                    method,
                    url,
                    json=json_body,
                    params=params,
                    headers=headers,
                )
            except httpx.ConnectError as e:
                if attempt < self._config.max_retries and not is_write:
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
                    f"Failed to connect after {attempt + 1} attempts: {e}",
                ) from e
            except httpx.TimeoutException as e:
                if is_write:
                    raise _write_state_unknown(method, path, f"timed out ({e!r})") from e
                if attempt < self._config.max_retries:
                    backoff = self._backoff_ms(attempt)
                    logger.warning("Timeout (attempt %d), retrying in %dms", attempt + 1, backoff)
                    await asyncio.sleep(backoff / 1000)
                    continue
                raise MarketConnectionError(f"Request timed out: {e}") from e
            except httpx.RequestError as e:
                # Any other transport failure, and a body httpx cannot decode
                # (DecodingError is a RequestError, not a TransportError; R4-1).
                if is_write:
                    raise _write_state_unknown(method, path, f"transport error ({e!r})") from e
                raise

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
                if is_write:
                    raise _write_state_unknown(method, path, f"server error {response.status_code}")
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
                error_data = response.json() if response.content else {}
                error_msg = error_data.get("message", response.text)
                code = error_data.get("code", "")

                if "insufficient" in error_msg.lower() or "balance" in error_msg.lower():
                    raise InsufficientBalanceError(error_msg)
                raise OrderRejectedError(f"[{code}] {error_msg}")

            if is_write and response.status_code == 409:
                raise _write_state_unknown(
                    method, path, "409 conflict (the venue may already hold this client_order_id)"
                )

            # Any 2xx on a write is an acceptance, read like a 200.
            if response.status_code in (200, 201) or (
                is_write and 200 <= response.status_code < 300
            ):
                if not response.content:
                    return {}
                try:
                    return response.json()
                except ValueError as e:
                    if not is_write:
                        raise
                    raise _write_state_unknown(
                        method,
                        path,
                        f"its {response.status_code} body is not JSON ({e})",
                        exchange_order_id=_order_id_in_text(response.text),
                    ) from e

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
        """Submit a limit order to Kalshi.

        Returns the order with exchange_order_id and updated status.
        """
        self._order_strategies[order.order_id] = order.strategy

        body = build_create_order_body(order)
        data = await self._request("POST", "/portfolio/orders", json_body=body, is_write=True)

        result = _parse_write_response(data, what="place_order")
        result.strategy = order.strategy
        return result

    async def cancel_order(self, order_id: str) -> Order:
        """Cancel a resting order on Kalshi."""
        data = await self._request("DELETE", f"/portfolio/orders/{order_id}", is_write=True)

        result = _parse_write_response(data, what="cancel_order")
        result.strategy = self._order_strategies.get(order_id, "")
        return result

    async def get_order(self, order_id: str) -> Order:
        """Get current state of an order."""
        data = await self._request("GET", f"/portfolio/orders/{order_id}")

        result = parse_order(data.get("order", data))
        result.strategy = self._order_strategies.get(order_id, "")
        return result

    # -------------------------------------------------------------------
    # MarketClient ABC — Portfolio
    # -------------------------------------------------------------------

    async def get_positions(self) -> list[Position]:
        """Get all open positions with pagination."""
        positions: list[Position] = []
        cursor: str | None = None

        while True:
            params: dict = {"limit": self._config.max_positions_per_page}
            if cursor:
                params["cursor"] = cursor

            data = await self._request("GET", "/portfolio/positions", params=params)

            # Required by the spec (GetPositionsResponse): an absent key is a payload
            # error, never "no positions" (#2473).
            for mp in _required_list(data, "market_positions"):
                pos = parse_position(mp)
                if pos.quantity > 0:
                    positions.append(pos)

            cursor = data.get("cursor")
            if not cursor or not data.get("market_positions"):
                break

        return positions

    async def get_balance_cents(self) -> int:
        """Get account cash balance in cents."""
        data = await self._request("GET", "/portfolio/balance")
        return int(data.get("balance", 0))

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        """Get fills, optionally filtered by order_id, with pagination."""
        fills: list[Fill] = []
        cursor: str | None = None

        while True:
            params: dict = {"limit": self._config.max_fills_per_page}
            if order_id:
                params["order_id"] = order_id
            if cursor:
                params["cursor"] = cursor

            data = await self._request("GET", "/portfolio/fills", params=params)

            for f in _required_list(data, "fills"):  # GetFillsResponse requires it (#2473)
                fills.append(parse_fill(f))

            cursor = data.get("cursor")
            if not cursor or not data.get("fills"):
                break

        return fills

    # -------------------------------------------------------------------
    # MarketClient ABC — Market data
    # -------------------------------------------------------------------

    async def get_orderbook(self, contract_id: str) -> OrderBook:
        """Get the current order book for a contract."""
        data = await self._request("GET", f"/markets/{contract_id}/orderbook")
        return parse_orderbook(data, contract_id)

    async def get_market_data(self, contract_id: str) -> MarketData:
        """Get latest market data for a contract."""
        data = await self._request("GET", f"/markets/{contract_id}")
        market = data.get("market", data)
        return parse_market_data(market)

    async def get_contract(self, contract_id: str) -> Contract:
        """Get contract metadata."""
        data = await self._request("GET", f"/markets/{contract_id}")
        market = data.get("market", data)
        return parse_contract(market)

    # -------------------------------------------------------------------
    # Batch operations (Kalshi-specific overrides)
    # -------------------------------------------------------------------

    async def batch_place_orders(self, orders: list[Order]) -> list[Order]:
        """Place up to 20 orders in a single API call.

        Kalshi's batch endpoint allows each order to independently succeed
        or fail. Returns all results.
        """
        if len(orders) > MAX_BATCH_SIZE:
            # Split into chunks
            results: list[Order] = []
            for i in range(0, len(orders), MAX_BATCH_SIZE):
                chunk = orders[i : i + MAX_BATCH_SIZE]
                results.extend(await self.batch_place_orders(chunk))
            return results

        # Track strategies
        for o in orders:
            self._order_strategies[o.order_id] = o.strategy

        body = build_batch_create_body(orders)
        data = await self._request(
            "POST",
            "/portfolio/orders/batched",
            json_body=body,
            is_write=True,
        )

        # The venue accepted the batch. Without one item per order (they pair by index) we
        # cannot tell which orders are live, so the whole batch is unknown (#2473 PR-1, F2).
        items = data.get("orders") if isinstance(data, dict) else None
        if not isinstance(items, list) or len(items) != len(orders):
            raise _write_state_unknown(
                "POST",
                "/portfolio/orders/batched",
                f"the 2xx body has no 'orders' list of {len(orders)} items: {data!r:.200}",
            )

        results = []
        for i, item in enumerate(items):
            if isinstance(item, dict) and item.get("error"):
                logger.warning("Batch order %d failed: %s", i, item["error"])
                order = orders[i]
                order.status = OrderStatus.REJECTED
                results.append(order)
            else:
                try:
                    result = _parse_write_response(item, what="batch_place_orders")
                except OrderStateUnknownError as exc:
                    # The venue accepted this item; its order may be live. Keep it as
                    # PENDING with the venue's id, never REJECTED (#2473 PR-1, P1).
                    order = orders[i]
                    order.status = OrderStatus.PENDING
                    order.exchange_order_id = exc.exchange_order_id or ""
                    logger.error("Batch order %d: %s", i, exc)
                    results.append(order)
                    continue
                result.strategy = orders[i].strategy
                results.append(result)

        return results

    async def cancel_all_orders(self, contract_id: str | None = None) -> int:
        """Cancel all open orders, optionally filtered by contract.

        Uses Kalshi's batch cancel for efficiency (0.2 tx per cancel).
        Paginates through all open orders using cursor (mirrors get_positions).
        """
        # Collect all open order IDs with pagination
        order_ids: list[str] = []
        cursor: str | None = None

        while True:
            params: dict = {"status": "resting", "limit": 200}
            if contract_id:
                params["ticker"] = contract_id
            if cursor:
                params["cursor"] = cursor

            data = await self._request("GET", "/portfolio/orders", params=params)
            for o in data.get("orders", []):
                order_ids.append(o["order_id"])

            cursor = data.get("cursor")
            if not cursor or not data.get("orders"):
                break

        if not order_ids:
            return 0

        # Batch cancel in chunks of 20
        cancelled = 0
        for i in range(0, len(order_ids), MAX_BATCH_SIZE):
            chunk = order_ids[i : i + MAX_BATCH_SIZE]
            body = build_batch_cancel_body(chunk)
            await self._request(
                "DELETE",
                "/portfolio/orders/batched",
                json_body=body,
                is_write=True,
            )
            cancelled += len(chunk)

        logger.info(
            "Cancelled %d orders%s",
            cancelled,
            f" for {contract_id}" if contract_id else "",
        )
        return cancelled

    # -------------------------------------------------------------------
    # Market discovery
    # -------------------------------------------------------------------

    async def get_events(
        self,
        *,
        series_ticker: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """List events, optionally filtered by series_ticker or status.

        Args:
            series_ticker: Filter by series (e.g., "KXNFL")
            status: Filter by status ("open", "closed", etc.)
            limit: Max results per page (Kalshi max 200)

        Returns:
            List of parsed event dicts.
        """
        events: list[dict] = []
        cursor: str | None = None

        while True:
            params: dict = {"limit": min(limit, 200)}
            if series_ticker:
                params["series_ticker"] = series_ticker
            if status:
                params["status"] = status
            if cursor:
                params["cursor"] = cursor

            data = await self._request("GET", "/events", params=params)

            for evt in data.get("events", []):
                events.append(parse_event(evt))

            cursor = data.get("cursor")
            if not cursor or not data.get("events"):
                break

        return events

    async def get_event(self, event_ticker: str) -> dict:
        """Get a single event by ticker.

        Args:
            event_ticker: The event ticker (e.g., "KXNFL-26-SB")

        Returns:
            Parsed event dict with markets list.
        """
        data = await self._request("GET", f"/events/{event_ticker}")
        event = data.get("event", data)
        result = parse_event(event)
        # Include inline markets if present
        result["markets"] = [parse_market_listing(m) for m in event.get("markets", [])]
        return result

    async def get_markets(
        self,
        *,
        event_ticker: str | None = None,
        series_ticker: str | None = None,
        status: str | None = None,
        tickers: list[str] | None = None,
        limit: int = 100,
        with_rules: bool = False,
        with_custom_strike: bool = False,
    ) -> list[dict]:
        """List markets with optional filters.

        Args:
            event_ticker: Filter by event
            series_ticker: Filter by series (e.g., "KXNFL")
            status: Filter by status ("active", "closed", etc.)
            tickers: Specific market tickers to fetch
            limit: Max results per page (Kalshi max 200)
            with_rules: Also return ``rules_primary``/``rules_secondary`` verbatim
                (opt-in; see :func:`parse_market_listing`)
            with_custom_strike: Also return the venue's ``custom_strike`` (opt-in)

        Returns:
            List of parsed market listing dicts.
        """
        markets: list[dict] = []
        cursor: str | None = None

        while True:
            params: dict = {"limit": min(limit, 200)}
            if event_ticker:
                params["event_ticker"] = event_ticker
            if series_ticker:
                params["series_ticker"] = series_ticker
            if status:
                params["status"] = status
            if tickers:
                params["tickers"] = ",".join(tickers)
            if cursor:
                params["cursor"] = cursor

            data = await self._request("GET", "/markets", params=params)

            for mkt in data.get("markets", []):
                markets.append(
                    parse_market_listing(
                        mkt, with_rules=with_rules, with_custom_strike=with_custom_strike
                    )
                )

            cursor = data.get("cursor")
            if not cursor or not data.get("markets"):
                break

        return markets

    async def get_market(self, ticker: str, *, with_rules: bool = False) -> dict:
        """Fetch a single market and return the parsed listing dict.

        Unlike `get_market_data`/`get_contract`, this surfaces the full
        `parse_market_listing` shape (bid/ask sizes, scalar-bracket geometry,
        settlement passthroughs) rather than the narrower MarketData/Contract
        dataclasses. ``with_rules`` is passed through (opt-in rules text).
        """
        data = await self._request("GET", f"/markets/{ticker}")
        return parse_market_listing(data.get("market", data), with_rules=with_rules)

    async def get_candlesticks(
        self,
        series_ticker: str,
        market_ticker: str,
        *,
        start_ts: int,
        end_ts: int,
        period_interval: int = 60,
    ) -> list[dict]:
        """Historical OHLC candles for one market (raw Kalshi dicts).

        ``period_interval`` is minutes (1, 60, 1440). Each candle carries
        ``end_period_ts`` plus ``price``/``yes_bid``/``yes_ask`` sub-dicts with
        ``*_dollars`` strings and ``volume_fp``/``open_interest_fp`` strings — the
        caller converts (``int(float(x) * 100)`` for prices). Returned unparsed
        so the observer can persist the venue's own numbers verbatim.
        """
        data = await self._request(
            "GET",
            f"/series/{series_ticker}/markets/{market_ticker}/candlesticks",
            params={
                "start_ts": int(start_ts),
                "end_ts": int(end_ts),
                "period_interval": int(period_interval),
            },
        )
        if "candlesticks" not in data:
            # Fail closed: an empty ladder history must be a loud shape error, not
            # a silent zero-row backfill (the repo's cardinal sin).
            raise ValueError(f"candlesticks payload missing 'candlesticks' key for {market_ticker}")
        return list(data["candlesticks"])

    # -------------------------------------------------------------------
    # Exchange status
    # -------------------------------------------------------------------

    async def get_exchange_status(self) -> dict:
        """Check if the Kalshi exchange is active and trading."""
        data = await self._request("GET", "/exchange/status")
        if not isinstance(data, dict):
            raise KalshiPayloadError(f"exchange status is not an object: {data!r:.200}")
        return data

    # -------------------------------------------------------------------
    # Diagnostics
    # -------------------------------------------------------------------

    @property
    def is_demo(self) -> bool:
        return self._demo

    @property
    def base_url(self) -> str:
        return self._base_url
