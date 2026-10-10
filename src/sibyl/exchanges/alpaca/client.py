"""
Alpaca MarketClient implementation for equity trading.

Implements the MarketClient ABC for the Alpaca brokerage. Handles API key
authentication, rate limiting, and response parsing. Supports both paper
and live trading via Alpaca's REST API v2.

Fractional shares are supported (critical for small portfolios).

All monetary values are converted to cents internally to match the Sibyl
convention (1 cent = $0.01).

Usage:
    from sibyl.exchanges.alpaca.client import AlpacaClient
    from sibyl.exchanges.alpaca.auth import AlpacaAuth

    auth = AlpacaAuth.from_env()
    client = AlpacaClient(auth=auth)

    balance = await client.get_balance_cents()
    order = await client.place_order(order)
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import httpx

from sibyl.exchanges.alpaca.auth import AlpacaAuth
from sibyl.exchanges.alpaca.schemas import (
    AlpacaAccount,
    AlpacaOptionsContract,
    AlpacaOptionsSnapshot,
    AlpacaOrder,
    AlpacaPosition,
    AlpacaQuote,
    _dollars_to_cents,
    amount_cents,
    require_dollar_amounts,
)
from sibyl.markets.base import (
    BrokerHolding,
    Contract,
    ContractNotFoundError,
    ContractType,
    DroppedPosition,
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
    PositionsSnapshot,
    RateLimitError,
    Side,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_RETRIES = 3
INITIAL_BACKOFF_MS = 200

# Alpaca rate limits: 200 requests per minute for most endpoints
DEFAULT_RATE_PER_SEC = 3  # Conservative: 180/min

# ---------------------------------------------------------------------------
# Status mapping
# ---------------------------------------------------------------------------

_ALPACA_STATUS_MAP: dict[str, OrderStatus] = {
    "new": OrderStatus.PENDING,
    "accepted": OrderStatus.OPEN,
    "pending_new": OrderStatus.PENDING,
    "accepted_for_bidding": OrderStatus.OPEN,
    "partially_filled": OrderStatus.PARTIAL,
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "expired": OrderStatus.CANCELLED,
    "done_for_day": OrderStatus.CANCELLED,
    "replaced": OrderStatus.CANCELLED,
    "pending_cancel": OrderStatus.OPEN,
    "pending_replace": OrderStatus.OPEN,
    "stopped": OrderStatus.CANCELLED,
    "rejected": OrderStatus.REJECTED,
    "suspended": OrderStatus.REJECTED,
    "calculated": OrderStatus.PENDING,
}


def _map_status(alpaca_status: str) -> OrderStatus:
    """Map Alpaca order status string to Sibyl OrderStatus enum."""
    return _ALPACA_STATUS_MAP.get(alpaca_status.lower(), OrderStatus.PENDING)


def _side_to_alpaca(side: Side) -> str:
    """Convert Sibyl Side enum to Alpaca side string."""
    if side in (Side.BUY, Side.YES):
        return "buy"
    return "sell"


def _alpaca_to_side(alpaca_side: str) -> Side:
    """Convert Alpaca side string to Sibyl Side enum."""
    return Side.BUY if alpaca_side.lower() == "buy" else Side.SELL


# Mapping of Alpaca's per-position/per-asset ``asset_class`` value to
# Sibyl's ``(domain, asset_class)`` tuple. Anything outside this set
# falls back to ``("equities", asset_class_value)`` with a warn log so
# we notice new product types as Alpaca ships them.
_ALPACA_ASSET_CLASS_TO_DOMAIN: dict[str, tuple[str, str]] = {
    "us_equity": ("equities", "us_equity"),
    "us_option": ("options", "us_option"),
    "crypto": ("crypto", "crypto"),
}


def _alpaca_asset_class_to_domain(asset_class: str, symbol: str = "") -> tuple[str, str]:
    """Map an Alpaca ``asset_class`` to a Sibyl ``(domain, asset_class)``.

    Used by both :meth:`AlpacaClient.get_positions` (per-position routing
    so options aren't silently filed as equities in positions_ledger) and
    :meth:`AlpacaClient.get_contract` (per-asset routing).

    Unknown classes log a structured warning and fall back to
    ``("equities", asset_class)`` so the entity is still ingested rather
    than dropped — but appears with the correct asset_class string for
    downstream consumers (OCaml-DX Greeks, dashboard) and a possibly
    wrong domain tag the operator can spot.
    """
    mapped = _ALPACA_ASSET_CLASS_TO_DOMAIN.get(asset_class)
    if mapped is None:
        logger.warning(
            "alpaca: unknown asset_class %r for %s; falling back to domain='equities'",
            asset_class,
            symbol or "<unknown>",
        )
        return ("equities", asset_class)
    return mapped


# ---------------------------------------------------------------------------
# Token bucket (same pattern as Kalshi client)
# ---------------------------------------------------------------------------


class _TokenBucket:
    """Token bucket rate limiter.

    Uses an asyncio.Lock to prevent concurrent acquires from going negative.
    """

    def __init__(self, rate: float, capacity: int | None = None):
        self.rate = rate
        self.capacity = capacity or int(rate)
        self._tokens = float(self.capacity)
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: int = 1) -> None:
        """Wait until tokens are available, then consume them."""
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
# AlpacaClient
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OptionLeg:
    """One leg of a multi-leg options package.

    ``ratio_qty`` is the leg's share of the package, not a contract count: a
    1x2 ratio spread and a butterfly both depend on unequal ratios, and
    flattening them to 1 silently changes the position's risk.
    """

    symbol: str
    side: Side
    ratio_qty: int = 1


class AlpacaClient(MarketClient):
    """Alpaca REST API client implementing the MarketClient interface.

    Features:
        - API key/secret header authentication
        - Token bucket rate limiting
        - Exponential backoff retry on 429/5xx
        - Paper and live trading support
        - Fractional share support
    """

    def __init__(
        self,
        auth: AlpacaAuth,
        max_retries: int = MAX_RETRIES,
        timeout_seconds: float = 30.0,
    ):
        self._auth = auth
        self._max_retries = max_retries
        self._timeout_seconds = timeout_seconds

        # Rate limiter
        self._limiter = _TokenBucket(DEFAULT_RATE_PER_SEC)

        # Lazy-initialized httpx clients (protected by asyncio.Lock)
        self._http: httpx.AsyncClient | None = None
        self._data_http: httpx.AsyncClient | None = None
        self._http_lock = asyncio.Lock()
        self._data_http_lock = asyncio.Lock()

        # Track order strategy names (not stored in Alpaca)
        self._order_strategies: dict[str, str] = {}

        logger.info(
            "AlpacaClient initialized (paper=%s, base=%s)",
            auth.paper,
            auth.base_url,
        )

    async def _client(self) -> httpx.AsyncClient:
        """Lazy-init httpx client for trading API."""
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

    async def _data_client(self) -> httpx.AsyncClient:
        """Lazy-init httpx client for market data API."""
        if self._data_http is None:
            async with self._data_http_lock:
                if self._data_http is None:
                    self._data_http = httpx.AsyncClient(
                        base_url=self._auth.data_url,
                        headers=self._auth.headers(),
                        timeout=httpx.Timeout(self._timeout_seconds),
                        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                    )
        return self._data_http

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
        use_data_api: bool = False,
    ) -> dict:
        """Make an authenticated request with rate limiting and retry."""
        await self._limiter.acquire()

        client = await (self._data_client() if use_data_api else self._client())

        for attempt in range(self._max_retries + 1):
            try:
                response = await client.request(
                    method,
                    path,
                    json=json_body,
                    params=params,
                )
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
                    logger.warning(
                        "Timeout (attempt %d), retrying in %dms",
                        attempt + 1,
                        backoff,
                    )
                    await asyncio.sleep(backoff / 1000)
                    continue
                raise MarketConnectionError(f"Request timed out: {e}") from e

            # Handle response status codes
            if response.status_code == 429:
                if attempt < self._max_retries:
                    backoff = self._backoff_ms(attempt, base_ms=1000)
                    logger.warning(
                        "Rate limited (attempt %d), backing off %dms",
                        attempt + 1,
                        backoff,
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

            if response.status_code == 404:
                raise ContractNotFoundError(f"Not found: {path}")

            if response.status_code == 422:
                error_data = response.json() if response.content else {}
                error_msg = error_data.get("message", response.text)
                if "insufficient" in error_msg.lower() or "buying power" in error_msg.lower():
                    raise InsufficientBalanceError(error_msg)
                raise OrderRejectedError(error_msg)

            if response.status_code in (400, 403):
                error_data = response.json() if response.content else {}
                error_msg = error_data.get("message", response.text)
                raise OrderRejectedError(error_msg)

            if response.status_code in (200, 201, 204):
                if response.status_code == 204 or not response.content:
                    return {}
                result: dict = response.json()
                return result

            # HTTP 207 Multi-Status: returned by Alpaca's DELETE /v2/orders
            # (bulk cancel). Each item in the response body has its own
            # status. Treat as success at the HTTP layer; the caller can
            # inspect the body if it needs per-order outcomes.
            if response.status_code == 207:
                if not response.content:
                    return {"results": []}
                body = response.json()
                return {"results": body} if isinstance(body, list) else body

            raise MarketError(f"Unexpected status {response.status_code}: {response.text}")

        raise MarketError("Exhausted retries")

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
        """Submit an order to Alpaca.

        Converts Sibyl cents to Alpaca dollar prices. Supports limit and
        market orders. For fractional shares (qty < 1), uses the notional
        field instead of qty.

        Returns the order with exchange_order_id and updated status.
        """
        self._order_strategies[order.order_id] = order.strategy

        alpaca_side = _side_to_alpaca(order.side)

        order_type = "limit"
        if hasattr(order, "order_type") and order.order_type == "market":
            order_type = "market"

        body: dict = {
            "symbol": order.contract_id,
            "side": alpaca_side,
            "type": order_type,
            "time_in_force": "day",
            "client_order_id": order.order_id,
        }
        if order_type == "limit":
            body["limit_price"] = str(order.price_cents / 100.0)

        # Alpaca uses qty as string; supports fractional shares
        body["qty"] = str(order.quantity)

        data = await self._request("POST", "/v2/orders", json_body=body)
        alpaca_order = AlpacaOrder.from_api(data)

        order.exchange_order_id = alpaca_order.order_id
        order.status = _map_status(alpaca_order.status)
        return order

    async def cancel_order(self, order_id: str) -> Order:
        """Cancel an open order on Alpaca.

        Accepts either the Alpaca exchange order ID (UUID returned by
        place_order as `exchange_order_id`) or a Sibyl client_order_id.
        Tries exchange-ID path first (DELETE /v2/orders/{id}), falls
        back to by_client_order_id if that 404s.

        Returns updated order with CANCELLED status.
        """
        # Primary path: Alpaca's canonical DELETE /v2/orders/{order_id}
        # where {order_id} is their UUID. This is what place_order returns
        # via `exchange_order_id` and is the authoritative identifier.
        try:
            await self._request("DELETE", f"/v2/orders/{order_id}")
        except ContractNotFoundError:
            # Fallback: caller passed a client_order_id. Translate via
            # the by_client_order_id endpoint. (GET first to find the
            # exchange id, then DELETE the canonical path.)
            data = await self._request(
                "GET",
                "/v2/orders:by_client_order_id",
                params={"client_order_id": order_id},
            )
            exchange_id = data.get("id") if isinstance(data, dict) else None
            if exchange_id:
                await self._request("DELETE", f"/v2/orders/{exchange_id}")
                order_id = exchange_id

        return await self.get_order(order_id)

    async def get_order(self, order_id: str) -> Order:
        """Get current state of an order.

        Accepts either the Alpaca exchange order UUID or a Sibyl
        client_order_id. UUIDs are 36 chars with hyphens at positions
        8/13/18/23 — that shape is the primary path; anything else
        falls back to the by_client_order_id query.
        """
        is_uuid = (
            len(order_id) == 36
            and order_id[8] == "-"
            and order_id[13] == "-"
            and order_id[18] == "-"
            and order_id[23] == "-"
        )
        if is_uuid:
            data = await self._request("GET", f"/v2/orders/{order_id}")
        else:
            data = await self._request(
                "GET",
                "/v2/orders:by_client_order_id",
                params={"client_order_id": order_id},
            )
        alpaca_order = AlpacaOrder.from_api(data)

        side = _alpaca_to_side(alpaca_order.side)
        status = _map_status(alpaca_order.status)

        # Determine price in cents
        price_cents = 0
        if alpaca_order.limit_price is not None:
            price_cents = _dollars_to_cents(alpaca_order.limit_price)
        elif alpaca_order.filled_avg_price is not None:
            price_cents = _dollars_to_cents(alpaca_order.filled_avg_price)

        # Ensure price_cents is at least 1 for Order validation
        if price_cents < 1:
            price_cents = 1

        qty = int(float(alpaca_order.qty))
        filled_qty = int(float(alpaca_order.filled_qty))
        avg_fill = (
            _dollars_to_cents(alpaca_order.filled_avg_price) if alpaca_order.filled_avg_price else 0
        )

        strategy = self._order_strategies.get(
            alpaca_order.client_order_id,
            self._order_strategies.get(order_id, ""),
        )

        return Order(
            order_id=alpaca_order.client_order_id or order_id,
            contract_id=alpaca_order.symbol,
            side=side,
            price_cents=price_cents,
            quantity=qty,
            order_type=OrderType.LIMIT,
            status=status,
            filled_quantity=filled_qty,
            avg_fill_price_cents=avg_fill,
            strategy=strategy,
            exchange_order_id=alpaca_order.order_id,
        )

    # -------------------------------------------------------------------
    # MarketClient ABC -- Portfolio
    # -------------------------------------------------------------------

    async def get_positions(self) -> list[Position]:
        """Get all open positions from Alpaca, including fractional shares.

        Sibyl's `Position.quantity` is currently `int`; Alpaca stores
        fractional shares as floats (e.g. AXON 1.686). The previous
        implementation dropped every sub-1-share position AND truncated
        the rest (1.686 → 1, losing 40% of the position value). Result:
        downstream consumers (Festina executor, dashboard) saw an
        artificially shrunk portfolio — operator reported "only 8
        positions" when there were actually 17.

        Current behavior: round-to-nearest (1.686 → 2, 9.97 → 10) so
        the int representation tracks economic reality. Positions that
        round to 0 (genuinely sub-share-sized like 0.10) are still
        skipped — Order.quantity must be ≥ 1 for any downstream order
        to validate. A small overstatement on rounding-up is preferable
        to silently hiding the position entirely.

        Domain routing: Alpaca returns ``asset_class`` per position
        (``us_equity`` / ``us_option`` / ``crypto``). We map this to
        Sibyl's ``domain`` AND propagate the raw ``asset_class`` string
        through to ``Position.asset_class`` so downstream OCaml-DX
        consumers (Greeks library, deep hedger) and Festina's portfolio
        gates see the correct tagging. Without this mapping options
        held at Alpaca are silently filed as ``domain="equities"`` in
        positions_ledger and never appear in the dashboard's options
        view. Unknown asset classes fall back to ``equities`` with a
        structured WARN log so we notice new Alpaca product types.

        Long-term fix: make Position.quantity Decimal-aware end-to-end.
        Tracked separately; this is the surgical patch.

        The holdings it drops are reported by :meth:`get_positions_snapshot`.
        """
        return list((await self.get_positions_snapshot()).positions)

    async def get_positions_snapshot(self) -> PositionsSnapshot:
        """ONE ``GET /v2/positions``: :meth:`get_positions`'s parse, plus what it dropped.

        A holding that rounds below one whole unit is not a ``Position``, but the
        broker holds it, so it is returned in ``dropped`` with Alpaca's own ``qty``
        (#2508: the positions reconciler must not read a dropped holding as absent).
        A position listed at qty 0 is not a holding: its symbol is in ``flat``, and
        a row for it is absent by the reconciler's normal rules (#2508 round 2).
        ``raw_count`` is the body's own length.

        ``holdings`` lists every holding as Alpaca reports it, dropped ones included
        (:class:`~sibyl.markets.base.BrokerHolding`): its own ``qty``, the int kept, and
        its own ``market_value`` ("Total dollar amount of the position", a required
        field) IN ALPACA'S OWN SIGN, None when it does not parse. Never re-signed by
        ``side``: the doctor's identity takes the broker's sign so that it can see a
        side we read wrong (#2509 round 3). The recorded pair
        (tests/fixtures/alpaca/{positions,account}.json, 2026-08-19) lists 3 shorts,
        each with a negative market_value, and equity less cash is the sum to 1c.

        A ``side`` other than "long" or "short" (any case) raises ``ValueError``
        (``AlpacaPosition.from_api``): the whole read fails, never a guessed sign.
        """
        data = await self._request("GET", "/v2/positions")

        positions: list[Position] = []
        dropped: list[DroppedPosition] = []
        flat: list[str] = []
        holdings: list[BrokerHolding] = []
        items: list[dict] = data if isinstance(data, list) else []
        for item in items:
            ap = AlpacaPosition.from_api(item)
            side = Side.BUY if ap.side == "long" else Side.SELL
            qty_float = abs(float(ap.qty))
            if qty_float == 0:
                flat.append(ap.symbol)
                continue
            # Round to nearest whole share. Drop only if rounding gives 0
            # (i.e. fractional positions ≤ 0.5 shares) — those can't be
            # represented as an int-valued Order without inflating to a
            # full share.
            qty_int = int(round(qty_float))
            value: int | None
            try:
                value = amount_cents(item.get("market_value"))
            except ValueError:
                value = None
            holdings.append(
                BrokerHolding(
                    contract_id=ap.symbol,
                    side=side,
                    raw_quantity=str(ap.qty),
                    kept_quantity=qty_int,
                    market_value_cents=value,
                )
            )
            if qty_int < 1:
                dropped.append(
                    DroppedPosition(contract_id=ap.symbol, side=side, raw_quantity=str(ap.qty))
                )
                continue

            avg_entry_cents = _dollars_to_cents(ap.avg_entry_price)
            domain, asset_class = _alpaca_asset_class_to_domain(ap.asset_class, ap.symbol)
            # Options carry a ×100 contract multiplier (1 contract = 100 shares);
            # equities/crypto are ×1. Mirrors the IBKR reconciler so the same
            # economic position isn't 100× asymmetric across brokers (audit H10).
            multiplier = 100 if asset_class == "us_option" else 1
            # Current per-unit mark from Alpaca's positions API (current_price is
            # the live mid); None-safe so a missing field leaves the row unmarked.
            try:
                current_price_cents: int | None = _dollars_to_cents(ap.current_price)
            except (ValueError, TypeError):
                current_price_cents = None

            positions.append(
                Position(
                    contract_id=ap.symbol,
                    side=side,
                    quantity=qty_int,
                    avg_entry_cents=avg_entry_cents,
                    domain=domain,
                    asset_class=asset_class,
                    multiplier=multiplier,
                    current_price_cents=current_price_cents,
                )
            )

        return PositionsSnapshot(
            positions=tuple(positions),
            dropped=tuple(dropped),
            raw_count=len(items),
            flat=tuple(flat),
            holdings=tuple(holdings),
        )

    async def get_balance_cents(self) -> int:
        """Get account equity in cents."""
        data = await self._request("GET", "/v2/account")
        account = AlpacaAccount.from_api(data)
        return account.equity_cents

    async def get_account(self) -> AlpacaAccount:
        """``GET /v2/account``, parsed: its cash and its equity come from ONE response.

        Raises ``ValueError`` unless the body carries a finite ``cash`` and ``equity``
        (#2509 round 1): the lenient parse reads a missing, null or invalid amount as 0,
        and a 0 written as the cash row, or judged as equity, is a wrong number.
        """
        data = await self._request("GET", "/v2/account")
        require_dollar_amounts(data, ("cash", "equity"))
        return AlpacaAccount.from_api(data)

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        """Get fills from filled orders.

        Alpaca does not have a dedicated fills endpoint; we derive fills
        from filled orders.
        """
        all_orders: list[dict] = []
        params: dict[str, str] = {"status": "filled", "limit": "500"}
        while True:
            data = await self._request("GET", "/v2/orders", params=params)
            page: list[dict] = data if isinstance(data, list) else []
            all_orders.extend(page)
            # Alpaca includes next_page_token for pagination
            if not page or len(page) < 500:
                break
            # Use the last order's ID as after parameter for next page
            last_id = page[-1].get("id", "")
            if not last_id:
                break
            params["after"] = last_id

        fills: list[Fill] = []

        for item in all_orders:
            alpaca_order = AlpacaOrder.from_api(item)

            # Skip if filtering by order_id and this doesn't match
            if order_id and (
                alpaca_order.order_id != order_id and alpaca_order.client_order_id != order_id
            ):
                continue

            filled_qty = int(float(alpaca_order.filled_qty))
            if filled_qty <= 0:
                continue

            fill_price = (
                _dollars_to_cents(alpaca_order.filled_avg_price)
                if alpaca_order.filled_avg_price
                else 0
            )

            fills.append(
                Fill(
                    fill_id=f"{alpaca_order.order_id}-fill",
                    order_id=alpaca_order.order_id,
                    contract_id=alpaca_order.symbol,
                    side=_alpaca_to_side(alpaca_order.side),
                    price_cents=fill_price,
                    quantity=filled_qty,
                    fee_cents=0,  # Alpaca is commission-free for most equities
                )
            )

        return fills

    # -------------------------------------------------------------------
    # MarketClient ABC -- Market data
    # -------------------------------------------------------------------

    async def get_orderbook(self, contract_id: str) -> OrderBook:
        """Get order book approximation from latest quote.

        Alpaca does not provide full L2 order book for equities via the
        standard API. We construct a single-level book from the NBBO quote.
        """
        quote = await self._get_latest_quote(contract_id)

        bids: list[OrderBookLevel] = []
        asks: list[OrderBookLevel] = []

        if quote.bid_price > 0:
            bids.append(
                OrderBookLevel(
                    price_cents=_dollars_to_cents(quote.bid_price),
                    quantity=quote.bid_size,
                )
            )
        if quote.ask_price > 0:
            asks.append(
                OrderBookLevel(
                    price_cents=_dollars_to_cents(quote.ask_price),
                    quantity=quote.ask_size,
                )
            )

        return OrderBook(
            contract_id=contract_id,
            yes_bids=bids,
            yes_asks=asks,
        )

    async def get_market_data(self, contract_id: str) -> MarketData:
        """Get latest market data for a symbol from the data API."""
        quote = await self._get_latest_quote(contract_id)

        bid_cents = _dollars_to_cents(quote.bid_price)
        ask_cents = _dollars_to_cents(quote.ask_price)
        mid_cents = (bid_cents + ask_cents) // 2 if (bid_cents and ask_cents) else 0

        return MarketData(
            contract_id=contract_id,
            last_price_cents=mid_cents,
            yes_bid_cents=bid_cents,
            yes_ask_cents=ask_cents,
            volume_24h=0,  # Not available from quote endpoint
            open_interest=0,
        )

    async def get_batch_quotes(self, symbols: list[str]) -> dict[str, MarketData]:
        """Fetch market data for many symbols in one call.

        Uses Alpaca's multi-symbol endpoint
        /v2/stocks/quotes/latest?symbols=A,B,C which returns a
        {"quotes": {"A": {...}, ...}} payload. Previously this method
        fanned out N parallel single-symbol calls, which both slowed the
        Festina execute path (~15-30s for 300 names) and exposed the
        account to Alpaca's 200 req/min data rate limit.

        Symbols that Alpaca omits from the response (delisted, halted)
        are silently dropped — callers must handle missing keys.
        Chunks at 200 symbols/request to stay inside the URL-length and
        rate-limit envelopes.
        """
        if not symbols:
            return {}

        CHUNK = 200
        result: dict[str, MarketData] = {}
        for i in range(0, len(symbols), CHUNK):
            chunk = symbols[i : i + CHUNK]
            try:
                data = await self._request(
                    "GET",
                    "/v2/stocks/quotes/latest",
                    params={"symbols": ",".join(chunk)},
                    use_data_api=True,
                )
            except Exception as exc:  # noqa: BLE001 — fall back to per-symbol on a hard failure
                logger.warning(
                    "Batch quotes chunk (%d symbols) failed: %s — falling back per-symbol",
                    len(chunk),
                    exc,
                )
                for sym in chunk:
                    try:
                        result[sym] = await self.get_market_data(sym)
                    except Exception:  # noqa: BLE001
                        pass
                continue
            quotes = data.get("quotes") or {}
            for sym, q in quotes.items():
                bid_cents = _dollars_to_cents(float(q.get("bp", 0)))
                ask_cents = _dollars_to_cents(float(q.get("ap", 0)))
                mid_cents = (bid_cents + ask_cents) // 2 if (bid_cents and ask_cents) else 0
                result[sym] = MarketData(
                    contract_id=sym,
                    last_price_cents=mid_cents,
                    yes_bid_cents=bid_cents,
                    yes_ask_cents=ask_cents,
                    volume_24h=0,
                    open_interest=0,
                )
        return result

    async def get_contract(self, contract_id: str) -> Contract:
        """Get asset metadata from Alpaca.

        Maps the Alpaca asset response to a Sibyl Contract.

        Asset-class routing: Alpaca's /v2/assets endpoint returns ``class``
        (us_equity / us_option / crypto). We use the shared
        ``_alpaca_asset_class_to_domain`` helper to derive the Sibyl
        ``domain`` ("equities" / "options" / "crypto"), and translate
        further to the legacy short ``Contract.asset_class`` label
        ("equity" / "option" / "etf" / "crypto") that the dashboard +
        downstream consumers expect. Without this routing options assets
        previously hardcoded to ``domain="equities"``, hiding them from
        the dashboard's options view.
        """
        data = await self._request("GET", f"/v2/assets/{contract_id}")

        raw_class = data.get("class", "us_equity")
        symbol = data.get("symbol", contract_id)
        domain, _native = _alpaca_asset_class_to_domain(raw_class, symbol)

        # Map raw Alpaca class → ContractType + Contract.asset_class label.
        # ETFs are signalled by raw_class == "etf" (Alpaca returns this for
        # SPY/QQQ/etc.); us_option maps to EQUITY contract_type since we
        # have no first-class OPTION enum yet, but asset_class="option".
        if raw_class == "us_equity":
            contract_type = ContractType.EQUITY
            short_class = "equity"
        elif raw_class == "us_option":
            contract_type = ContractType.EQUITY
            short_class = "option"
        elif raw_class == "crypto":
            contract_type = ContractType.EQUITY
            short_class = "crypto"
        else:
            contract_type = ContractType.ETF
            short_class = "etf"

        tradable = data.get("tradable", False)
        status = data.get("status", "inactive")

        return Contract(
            contract_id=symbol,
            event_id="",  # No event concept for equities
            title=data.get("name", contract_id),
            contract_type=contract_type,
            domain=domain,
            asset_class=short_class,
            is_active=tradable and status == "active",
        )

    # -------------------------------------------------------------------
    # Options API
    # -------------------------------------------------------------------

    async def get_options_chain(
        self,
        underlying: str,
        *,
        expiration_date_gte: str | None = None,
        expiration_date_lte: str | None = None,
        option_type: str | None = None,
        strike_price_gte: float | None = None,
        strike_price_lte: float | None = None,
        limit: int = 100,
    ) -> list[AlpacaOptionsContract]:
        """Get options chain for an underlying symbol.

        Queries GET /v2/options/contracts with optional filters.

        Args:
            underlying: Underlying symbol (e.g. "AAPL")
            expiration_date_gte: Min expiry (ISO date, e.g. "2025-06-01")
            expiration_date_lte: Max expiry
            option_type: "call" or "put"
            strike_price_gte: Min strike price in dollars
            strike_price_lte: Max strike price in dollars
            limit: Max contracts to return (default 100)

        Returns:
            List of AlpacaOptionsContract.
        """
        params: dict[str, str] = {
            "underlying_symbols": underlying,
            "limit": str(limit),
        }
        if expiration_date_gte:
            params["expiration_date_gte"] = expiration_date_gte
        if expiration_date_lte:
            params["expiration_date_lte"] = expiration_date_lte
        if option_type:
            params["type"] = option_type
        if strike_price_gte is not None:
            params["strike_price_gte"] = str(strike_price_gte)
        if strike_price_lte is not None:
            params["strike_price_lte"] = str(strike_price_lte)

        # Follow page_token until exhausted. Alpaca returns up to `limit` per
        # page — for SPY/QQQ with 100+ strikes, single-page limit silently
        # truncated the tail. Max 10 pages (1000 contracts) as safety.
        all_contracts: list[AlpacaOptionsContract] = []
        max_pages = 10
        for _ in range(max_pages):
            data = await self._request(
                "GET",
                "/v2/options/contracts",
                params=params,
            )
            if not isinstance(data, dict):
                break
            page = data.get("option_contracts", [])
            all_contracts.extend(AlpacaOptionsContract.from_api(c) for c in page)
            next_token = data.get("next_page_token")
            if not next_token:
                break
            params["page_token"] = next_token
        return all_contracts

    async def get_options_snapshot(
        self,
        symbols: list[str],
    ) -> dict[str, AlpacaOptionsSnapshot]:
        """Get latest snapshots for option symbols.

        Queries GET /v1beta1/options/snapshots with OCC symbols.

        Args:
            symbols: List of OCC symbols (e.g. ["AAPL250620C00150000"])

        Returns:
            Dict mapping symbol to AlpacaOptionsSnapshot.
        """
        params: dict[str, str] = {
            "symbols": ",".join(symbols),
        }

        data = await self._request(
            "GET",
            "/v1beta1/options/snapshots",
            params=params,
            use_data_api=True,
        )

        snapshots: dict[str, AlpacaOptionsSnapshot] = {}
        snap_data = data.get("snapshots", {}) if isinstance(data, dict) else {}
        for sym, snap in snap_data.items():
            snapshots[sym] = AlpacaOptionsSnapshot.from_api(sym, snap)
        return snapshots

    async def place_options_order(
        self,
        symbol: str,
        side: Side,
        qty: int,
        limit_price_cents: int,
        *,
        order_id: str = "",
    ) -> Order:
        """Place an options order via Alpaca.

        Args:
            symbol: OCC symbol (e.g. "AAPL250620C00150000")
            side: Side.BUY or Side.SELL
            qty: Number of contracts
            limit_price_cents: Limit price per contract in cents
            order_id: Optional client order ID

        Returns:
            Order with exchange details populated.
        """
        body: dict = {
            "symbol": symbol,
            "side": _side_to_alpaca(side),
            "type": "limit",
            "time_in_force": "day",
            "limit_price": str(limit_price_cents / 100.0),
            "qty": str(qty),
            "order_class": "simple",
            "asset_class": "us_option",
        }
        if order_id:
            body["client_order_id"] = order_id

        data = await self._request("POST", "/v2/orders", json_body=body)
        alpaca_order = AlpacaOrder.from_api(data)

        return Order(
            order_id=order_id or alpaca_order.client_order_id,
            contract_id=symbol,
            side=side,
            price_cents=limit_price_cents,
            quantity=qty,
            status=_map_status(alpaca_order.status),
            exchange_order_id=alpaca_order.order_id,
        )

    async def place_multileg_options_order(
        self,
        *,
        legs: Sequence[OptionLeg],
        qty: int,
        net_price_cents: int,
        side: Side,
        order_id: str = "",
    ) -> Order:
        """Place a defined-risk multi-leg options package (Alpaca ``mleg``).

        WHY THIS EXISTS. Until 2026-08-17 ``order_class`` was hardcoded to
        ``"simple"`` and ``mleg`` appeared nowhere in the codebase, so the
        system could not submit a multi-leg options order at all. Nine of the
        eleven ADR-023 Phase-4 campaign arms name multi-leg structures, so they
        were unsubmittable BY CONSTRUCTION — a perfectly orchestrated fleet
        would still have produced nothing from them. The tenth, ``butterfly``,
        placed 52 single-leg orders (51 buys to 1 sell, re-buying the same
        contract hours apart) and decayed to zero in 8 days holding naked long
        premium it believed was a defined-risk structure.

        It also matters for sizing: on a $10k sleeve at the 10% cap, a vertical
        spread fits comfortably while the single-leg alternatives do not — a
        short option has undefined risk, a long option is a premium-decay bet.

        THE SIGN CONVENTION, settled by the broker's own fill record rather
        than by argument. A live 752/747 put credit spread was submitted with a
        POSITIVE ``0.34`` and came back ``filled_avg_price = -0.52`` (sold 752P
        @3.14, bought 747P @2.62 = 0.52 credit received). **Negative is the net
        credit.** The positive limit had therefore instructed "pay up to 34c"
        rather than "receive at least 34c" — an 86c swing in the wrong
        direction, and the reason it filled instantly on the first poll. Four
        of seven review legs asserted this convention and one asserted the
        opposite; only the fill record could decide it.

        ``side`` is CROSS-CHECKED against that sign, which is what makes it
        load-bearing. Previously it was caller-supplied, used only to label the
        returned ``Order``, and validated against nothing — all seven review
        legs flagged that a desync silently writes an inverted position record.
        Selling a package means collecting a credit, so ``Side.SELL`` with a
        positive net price is a contradiction, and it is precisely the
        contradiction the live order contained.

        Args:
            legs: 2-4 legs; each carries its own symbol, side and ratio.
            qty: Number of PACKAGES (each leg trades ``qty * ratio_qty``).
            net_price_cents: SIGNED net package price in cents. NEGATIVE for a
                credit received, POSITIVE for a debit paid. Zero is refused.
            side: ``Side.SELL`` to sell the package (credit), ``Side.BUY`` to
                buy it (debit). Must agree with the sign of ``net_price_cents``.
            order_id: Optional client order ID.

        Raises:
            ValueError: on a package the broker would reject anyway, refused
                locally so the error names the real problem.
        """
        if not 2 <= len(legs) <= 4:
            raise ValueError(
                f"a multi-leg package needs 2 to 4 legs, got {len(legs)}. A single leg "
                "belongs on place_options_order (it carries that path's sizing and "
                "logging); more than 4 exceeds Alpaca's mleg ceiling."
            )
        if qty <= 0:
            raise ValueError(f"qty must be positive, got {qty}")
        if net_price_cents == 0:
            raise ValueError(
                "net_price_cents must be non-zero: zero is neither a credit nor a debit, "
                "so it cannot be cross-checked against `side`, and a free package is a "
                "pricing bug rather than an order"
            )
        if side == Side.SELL and net_price_cents > 0:
            raise ValueError(
                f"selling a package collects a CREDIT, so net_price_cents must be negative, "
                f"got +{net_price_cents}c. A positive price instructs the broker to PAY that "
                "much — the exact inversion the 2026-08-17 live order contained."
            )
        if side == Side.BUY and net_price_cents < 0:
            raise ValueError(
                f"buying a package pays a DEBIT, so net_price_cents must be positive, "
                f"got {net_price_cents}c (a credit)."
            )
        for leg in legs:
            if leg.ratio_qty <= 0:
                raise ValueError(
                    f"leg {leg.symbol} has ratio_qty={leg.ratio_qty}; a non-positive ratio "
                    "silently drops that leg's risk from the package while the caller "
                    "still believes the position is hedged"
                )
        symbols = [leg.symbol for leg in legs]
        if len(set(symbols)) != len(symbols):
            raise ValueError(
                f"duplicate leg symbols in the package: {symbols}. Inside one package this "
                "is either a typo or a net position the caller has not reasoned about."
            )

        body: dict = {
            # NO top-level "symbol" — Alpaca rejects one on an mleg order; the
            # legs own the symbols. Copying the single-leg body is the obvious
            # wrong first guess, so it is pinned by a test.
            "order_class": "mleg",
            "type": "limit",
            "time_in_force": "day",
            # Signed: negative == net credit, per the broker's fill record.
            "limit_price": str(net_price_cents / 100.0),
            "qty": str(qty),
            "legs": [
                {
                    "symbol": leg.symbol,
                    "ratio_qty": str(leg.ratio_qty),
                    "side": _side_to_alpaca(leg.side),
                }
                for leg in legs
            ],
        }
        if order_id:
            body["client_order_id"] = order_id

        data = await self._request("POST", "/v2/orders", json_body=body)
        alpaca_order = AlpacaOrder.from_api(data)

        return Order(
            # A package has no single contract; the joined symbols identify it
            # without pretending one leg is the position. SORTED, so [A,B] and
            # [B,A] are the same package: joining in call order would fragment
            # positions instead of netting them, and let two "different"
            # contracts be simultaneously long and short the identical spread.
            contract_id="+".join(sorted(symbols)),
            order_id=order_id or alpaca_order.client_order_id,
            side=side,
            # MAGNITUDE here, direction in `side` — the same convention Order
            # and Position use everywhere else (Order enforces price_cents >= 1).
            # The SIGN is a wire-level detail of Alpaca's net package price and
            # must not leak into the domain type, where it would read as a
            # negative price rather than as a credit.
            price_cents=abs(net_price_cents),
            quantity=qty,
            status=_map_status(alpaca_order.status),
            # Distinct from the client id above. Polling the client id 404s —
            # the two-ID bug the 2026-08-17 live smoke trade exposed.
            exchange_order_id=alpaca_order.order_id,
        )

    # -------------------------------------------------------------------
    # Batch operations
    # -------------------------------------------------------------------

    async def cancel_all_orders(self, contract_id: str | None = None) -> int:
        """Cancel all open orders, optionally filtered by symbol.

        Alpaca supports bulk cancel via DELETE /v2/orders.
        """
        if contract_id is None:
            # Alpaca supports DELETE /v2/orders to cancel all. `_request`
            # wraps the 207 Multi-Status LIST into {"results": [...]} — this
            # reader used `len(data) if isinstance(data, list) else 0`, so the
            # count was ALWAYS ZERO: every bulk cancel reported "nothing
            # cancelled" while cancelling everything (P2b, pinned by a
            # captured-shape contract test).
            data = await self._request("DELETE", "/v2/orders")
            results = data.get("results", []) if isinstance(data, dict) else data
            if not isinstance(results, list):
                results = []
            # SUCCESSES only (panel, 7/7): each 207 item carries its own
            # per-order status, and len() counted a 500 as "cancelled" — the
            # misreport that leaves a live order on the book while the caller
            # believes the account is flat. A malformed item with no status
            # counts as FAILURE, never success.
            cancelled = sum(
                1 for r in results if isinstance(r, dict) and 200 <= int(r.get("status") or 0) < 300
            )
        else:
            # Filter by symbol: list open orders then cancel matching
            params: dict[str, str] = {"status": "open", "symbols": contract_id}
            data = await self._request("GET", "/v2/orders", params=params)
            orders_list: list[dict] = data if isinstance(data, list) else []
            cancelled = 0
            for item in orders_list:
                oid = item.get("id", "")
                if oid:
                    try:
                        await self._request("DELETE", f"/v2/orders/{oid}")
                        cancelled += 1
                    except MarketError:
                        logger.warning("Failed to cancel order %s", oid)

        logger.info(
            "Cancelled %d orders%s",
            cancelled,
            f" for {contract_id}" if contract_id else "",
        )
        return cancelled

    # -------------------------------------------------------------------
    # Internal helpers
    # -------------------------------------------------------------------

    async def _get_latest_quote(self, symbol: str) -> AlpacaQuote:
        """Fetch the latest NBBO quote for a symbol from the data API."""
        data = await self._request(
            "GET",
            f"/v2/stocks/{symbol}/quotes/latest",
            use_data_api=True,
        )
        quote = AlpacaQuote.from_api(data)
        # Backfill symbol if not in the response
        if not quote.symbol:
            quote.symbol = symbol
        return quote

    # -------------------------------------------------------------------
    # Cleanup
    # -------------------------------------------------------------------

    async def close(self) -> None:
        """Close httpx client connections."""
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        if self._data_http is not None:
            await self._data_http.aclose()
            self._data_http = None

    # -------------------------------------------------------------------
    # Diagnostics
    # -------------------------------------------------------------------

    @property
    def is_paper(self) -> bool:
        """True if using paper trading endpoint."""
        return self._auth.paper

    @property
    def base_url(self) -> str:
        """Trading API base URL."""
        return self._auth.base_url


def _price_string_to_cents(raw: Any) -> int:
    """A decimal price STRING in dollars -> integer cents. Never via float.

    ``float("3.14") * 100`` is ``313.99999999999994``, which truncates to 313 —
    a one-cent error per leg per fill, silently biased DOWNWARD, on the input
    to every NAV and PSR number downstream. Decimal parses the string exactly.

    Rounds half-up rather than truncating (Alpaca can report sub-cent option
    prices); truncation always loses value in the same direction. Anything
    unparseable or non-positive becomes 0, which is the sleeve ledger's own
    "invalid, skip this entry" signal — raising here would take down the order
    path over a logging concern. A single leg cannot legitimately be negative;
    the NET package price can be (that is how a credit is expressed), so a
    negative in a LEG field means the net was written there by mistake.
    """
    if raw is None:
        return 0
    try:
        d = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return 0
    if not d.is_finite() or d <= 0:
        return 0
    return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def multileg_trade_log_legs(order_payload: Any) -> list[dict]:
    """Alpaca ``mleg`` order (``?nested=true``) -> trade-log leg dicts.

    THE WIRE THIS CONNECTS. ``options_sleeve`` books a multi-leg entry from
    per-leg ``fill_price_cents`` and ``append_trade_log_entry`` writes whatever
    leg dicts it is handed — but nothing produced those dicts from a broker
    response, so a spread order logged legs with no price and the ledger
    skipped the entry. The multi-leg capability was inert for measurement
    without this.

    Every leg is kept, including an unfilled one: the ledger's own guard skips
    a priceless leg, and dropping it here would make a PARTIAL fill look
    complete. ``qty`` is per-leg contracts (packages x ratio), not packages.
    """
    legs = (order_payload or {}).get("legs") or []
    packages = 0
    try:
        packages = int(Decimal(str((order_payload or {}).get("qty") or 1)))
    except (InvalidOperation, ValueError, TypeError):
        packages = 1
    packages = max(1, packages)

    out: list[dict] = []
    for leg in legs:
        if not isinstance(leg, dict):
            continue
        try:
            ratio = max(1, int(Decimal(str(leg.get("ratio_qty") or 1))))
        except (InvalidOperation, ValueError, TypeError):
            ratio = 1
        try:
            filled = max(0, int(Decimal(str(leg.get("filled_qty") or 0))))
        except (InvalidOperation, ValueError, TypeError):
            filled = 0
        out.append(
            {
                "symbol": str(leg.get("symbol") or ""),
                "side": str(leg.get("side") or "").lower(),
                "qty": packages * ratio,
                "filled_qty": filled,
                "fill_price_cents": _price_string_to_cents(leg.get("filled_avg_price")),
            }
        )
    return out
