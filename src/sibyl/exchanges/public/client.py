"""
Public.com MarketClient implementation.

Wraps the official ``publicdotcom-py`` SDK (``AsyncPublicApiClient``) to
present Sibyl's standard ``MarketClient`` interface. Unlike other Sibyl
exchanges that use raw ``httpx.AsyncClient``, this client delegates HTTP,
auth token lifecycle, and retry logic to the SDK.

Supports equities, options, crypto, ETFs, and bonds. Commission-free for
US equities.

Usage:
    from sibyl.exchanges.public.auth import PublicAuth
    from sibyl.exchanges.public.client import PublicClient

    auth = PublicAuth.from_env()
    client = PublicClient(auth=auth)

    balance = await client.get_balance_cents()
    positions = await client.get_positions()
"""

# mypy: disable-error-code="no-any-return,call-arg,arg-type"
# SDK (publicdotcom-py) has incomplete type stubs — suppress SDK-induced errors.
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import uuid4

from public_api_sdk import (
    AsyncPublicApiClient,
    OrderInstrument,
)
from public_api_sdk import (
    InstrumentType as SdkInstrumentType,
)
from public_api_sdk.exceptions import (
    APIError as SdkAPIError,
)
from public_api_sdk.exceptions import (
    AuthenticationError as SdkAuthenticationError,
)
from public_api_sdk.exceptions import (
    NotFoundError as SdkNotFoundError,
)
from public_api_sdk.exceptions import (
    RateLimitError as SdkRateLimitError,
)
from public_api_sdk.exceptions import (
    ServerError as SdkServerError,
)
from public_api_sdk.exceptions import (
    ValidationError as SdkValidationError,
)
from public_api_sdk.models import (
    CancelAndReplaceRequest,
    HistoryRequest,
    MultilegOrderRequest,
    OptionChainRequest,
    OptionExpirationsRequest,
    OrderRequest,
    PreflightMultiLegRequest,
    PreflightRequest,
    SubscriptionConfig,
)
from public_api_sdk.models import (
    OptionType as SdkOptionType,
)
from public_api_sdk.models.order import (
    OrderExpirationRequest,
    TimeInForce,
)
from public_api_sdk.models.order import (
    OrderStatus as SdkOrderStatus,
)
from public_api_sdk.models.order import (
    OrderType as SdkOrderType,
)

from sibyl.exchanges.public.auth import PublicAuth
from sibyl.exchanges.public.schemas import (
    _cents_to_decimal,
    _dollars_to_cents,
    _sdk_side_to_sibyl,
    _side_to_sdk,
    build_order_request,
    sdk_instrument_to_contract,
    sdk_order_to_sibyl,
    sdk_positions_snapshot,
    sdk_quote_to_market_data,
    sdk_quote_to_orderbook,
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
    OrderStatus,
    Position,
    PositionsSnapshot,
    RateLimitError,
    Side,
)

if TYPE_CHECKING:
    from public_api_sdk.models import (
        HistoryResponsePage,
        OptionChainResponse,
        Portfolio,
        PreflightMultiLegResponse,
        PreflightResponse,
    )
    from public_api_sdk.models.async_new_order import AsyncNewOrder

# Terminal states — orders in these states should not be cancelled.
_TERMINAL_STATUSES = frozenset(
    {
        SdkOrderStatus.FILLED,
        SdkOrderStatus.CANCELLED,
        SdkOrderStatus.QUEUED_CANCELLED,
        SdkOrderStatus.REJECTED,
        SdkOrderStatus.EXPIRED,
        SdkOrderStatus.REPLACED,
    }
)

logger = logging.getLogger(__name__)


class PublicClient(MarketClient):
    """Public.com REST API client wrapping the official AsyncPublicApiClient SDK.

    Unlike other Sibyl exchanges that use raw httpx.AsyncClient, this client
    delegates to the official SDK which handles:
    - Token lifecycle (auto-refresh with 5-min buffer before expiry)
    - Retry logic (exponential backoff for 429/5xx, up to 3 retries)
    - HTTPS enforcement

    The MarketClient ABC is fully implemented. Public.com-specific features
    (options chains, greeks, preflight, multi-leg orders, fractional/notional
    orders) are exposed as additional methods.
    """

    def __init__(self, auth: PublicAuth) -> None:
        self._auth = auth
        self._sdk: AsyncPublicApiClient | None = None
        self._sdk_lock = asyncio.Lock()

    async def _client(self) -> AsyncPublicApiClient:
        """Lazy-initialize the SDK client (double-checked locking)."""
        if self._sdk is None:
            async with self._sdk_lock:
                if self._sdk is None:
                    self._sdk = AsyncPublicApiClient(
                        auth_config=self._auth.sdk_auth_config,
                        config=self._auth.sdk_client_config,
                    )
        return self._sdk

    # ------------------------------------------------------------------
    # Error mapping
    # ------------------------------------------------------------------

    async def _call_sdk(self, coro):
        """Await an SDK coroutine, translating exceptions to Sibyl errors.

        The SDK raises ``ValueError`` for local validation failures (bad UUID,
        Decimal precision) *before* any network call.  These are mapped to
        ``OrderRejectedError`` so callers don't need to catch raw ValueErrors.
        """
        try:
            return await coro
        except ValueError as e:
            # SDK local validation (bad order_id UUID, bad Decimal, etc.)
            raise OrderRejectedError(f"Validation failed: {e}") from e
        except SdkNotFoundError as e:
            raise ContractNotFoundError(str(e)) from e
        except SdkValidationError as e:
            msg = str(e).lower()
            if "buying power" in msg or "insufficient" in msg:
                raise InsufficientBalanceError(str(e)) from e
            raise OrderRejectedError(str(e)) from e
        except SdkRateLimitError as e:
            retry_ms = (e.retry_after or 1) * 1000
            raise RateLimitError(retry_after_ms=retry_ms) from e
        except SdkAuthenticationError as e:
            raise MarketError(f"Public.com authentication failed: {e}") from e
        except SdkServerError as e:
            raise MarketConnectionError(str(e)) from e
        except SdkAPIError as e:
            raise MarketError(str(e)) from e

    # ==================================================================
    # MarketClient ABC — 9 abstract methods
    # ==================================================================

    async def place_order(self, order: Order) -> Order:
        """Submit a limit order to Public.com (regular hours).

        Generates a UUID4 for the SDK's deduplication key. The order placement
        is asynchronous on Public.com — the returned order starts as PENDING.

        For extended hours (pre-market / after-hours), use
        ``place_order_extended_hours()`` instead.
        """
        return await self._place_order_impl(order, extended_hours=False)

    async def place_order_extended_hours(self, order: Order) -> Order:
        """Submit a limit order in EXTENDED session (pre-market 4 AM, after-hours 8 PM ET).

        Same as ``place_order()`` but targets the extended trading session.
        Only supported for equities on Public.com.
        """
        return await self._place_order_impl(order, extended_hours=True)

    async def _place_order_impl(self, order: Order, *, extended_hours: bool) -> Order:
        """Internal: submit order with session selection."""
        sdk = await self._client()
        order_request = build_order_request(order, extended_hours=extended_hours)
        new_order = await self._call_sdk(sdk.place_order(order_request))

        order.exchange_order_id = new_order.order_id
        order.status = OrderStatus.PENDING
        order.updated_at = datetime.now(UTC)
        return order

    async def cancel_order(self, order_id: str) -> Order:
        """Cancel an order and return its updated state.

        Cancellation on Public.com is asynchronous — we issue the cancel
        then poll ``get_order`` for the confirmed state.
        """
        sdk = await self._client()
        await self._call_sdk(sdk.cancel_order(order_id))
        sdk_order = await self._call_sdk(sdk.get_order(order_id))
        return sdk_order_to_sibyl(sdk_order)

    async def get_order(self, order_id: str) -> Order:
        """Get current state of an order."""
        sdk = await self._client()
        sdk_order = await self._call_sdk(sdk.get_order(order_id))
        return sdk_order_to_sibyl(sdk_order)

    async def get_positions(self) -> list[Position]:
        """Get all open positions (filters sub-1-share fractional holdings).

        Fractional positions (e.g. 0.15 shares of XOM) are filtered out
        because the MarketClient ABC uses ``int`` quantities. Use
        ``get_portfolio_raw()`` for the full picture including fractionals.
        The holdings it drops are reported by :meth:`get_positions_snapshot`.
        """
        return list((await self.get_positions_snapshot()).positions)

    async def get_positions_snapshot(self) -> PositionsSnapshot:
        """ONE ``get_portfolio``: :meth:`get_positions`'s parse, plus the sub-share
        holdings it dropped and the portfolio's own position count (#2508)."""
        sdk = await self._client()
        portfolio = await self._call_sdk(sdk.get_portfolio())
        return sdk_positions_snapshot(portfolio.positions or [])

    async def get_balance_cents(self) -> int:
        """Get total account equity in cents.

        Sums all asset types (stock, cash, options, crypto, bonds) from the
        portfolio equity breakdown. This is TOTAL equity — for the funds that can
        actually fund a *new buy*, use :meth:`get_buying_power_cents` instead (a
        fully-invested account has high equity but ~$0 free cash).
        """
        sdk = await self._client()
        portfolio = await self._call_sdk(sdk.get_portfolio())
        total = sum(
            (eq.value for eq in (portfolio.equity or [])),
            Decimal(0),
        )
        return _dollars_to_cents(total)

    async def get_buying_power_cents(self) -> int:
        """Available CASH-only buying power in cents (settled funds that fund a buy).

        NOT total account equity (that is :meth:`get_balance_cents`). Reads
        ``portfolio.buying_power.cash_only_buying_power`` — the conservative floor
        for a cash equity sleeve. Margin buying power is deliberately NOT used:
        festina is a cash sleeve, and margin BP would let a leveraged buy pass a
        cash-floor check. Fails CLOSED — a missing field falls back to the CASH
        equity entry, then to 0 (blocks a buy) rather than over-funding it.

        SDK field names verified against publicdotcom-py on gmk:
        ``Portfolio.buying_power.cash_only_buying_power`` (Decimal).
        """
        sdk = await self._client()
        portfolio = await self._call_sdk(sdk.get_portfolio())
        bp = getattr(portfolio, "buying_power", None)
        cash_bp = getattr(bp, "cash_only_buying_power", None) if bp is not None else None
        if cash_bp is not None:
            return _dollars_to_cents(cash_bp)
        # Fallback: the settled CASH entry in the equity breakdown.
        for eq in portfolio.equity or []:
            if str(getattr(eq, "type", "")).upper().endswith("CASH"):
                return _dollars_to_cents(eq.value)
        return 0

    async def get_orderbook(self, contract_id: str) -> OrderBook:
        """Get a single-level order book from the NBBO quote."""
        sdk = await self._client()
        instrument = OrderInstrument(symbol=contract_id, type=SdkInstrumentType.EQUITY)
        quotes = await self._call_sdk(sdk.get_quotes([instrument]))
        if not quotes:
            raise ContractNotFoundError(f"No quote for {contract_id}")
        return sdk_quote_to_orderbook(quotes[0], contract_id)

    async def get_market_data(self, contract_id: str) -> MarketData:
        """Get latest market data snapshot from a quote."""
        sdk = await self._client()
        instrument = OrderInstrument(symbol=contract_id, type=SdkInstrumentType.EQUITY)
        quotes = await self._call_sdk(sdk.get_quotes([instrument]))
        if not quotes:
            raise ContractNotFoundError(f"No quote for {contract_id}")
        return sdk_quote_to_market_data(quotes[0], contract_id)

    async def get_contract(self, contract_id: str) -> Contract:
        """Get instrument metadata as a Sibyl Contract."""
        sdk = await self._client()
        instrument = await self._call_sdk(sdk.get_instrument(contract_id, SdkInstrumentType.EQUITY))
        return sdk_instrument_to_contract(
            contract_id,
            instrument.instrument.type if instrument.instrument else SdkInstrumentType.EQUITY,
        )

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        """Get fills derived from order fill data.

        Public.com doesn't have a dedicated fills endpoint. If ``order_id``
        is given, we derive the fill from the order's ``filled_quantity``
        and ``average_price``. Without an order_id, returns fills from all
        filled orders in the current portfolio.

        Note: ``fill_id`` encodes the current ``filled_quantity`` to produce
        a stable surrogate key per fill state. For partially-filled orders,
        the fill_id will change as more shares fill.
        """
        sdk = await self._client()

        def _fill_from_sdk_order(sdk_order) -> Fill | None:
            """Build a Fill from an SDK order, or None if not filled."""
            filled_qty = int(sdk_order.filled_quantity or 0)
            if filled_qty <= 0:
                return None
            closed = sdk_order.closed_at or datetime.now(UTC)
            if closed.tzinfo is None:
                closed = closed.replace(tzinfo=UTC)
            return Fill(
                fill_id=f"{sdk_order.order_id}-fill-{filled_qty}",
                order_id=sdk_order.order_id,
                contract_id=sdk_order.instrument.symbol,
                side=_sdk_side_to_sibyl(sdk_order.side),
                price_cents=_dollars_to_cents(sdk_order.average_price),
                quantity=filled_qty,
                fee_cents=0,  # Public.com is commission-free
                executed_at=closed,
            )

        if order_id is not None:
            sdk_order = await self._call_sdk(sdk.get_order(order_id))
            fill = _fill_from_sdk_order(sdk_order)
            return [fill] if fill else []

        # No order_id: collect fills from all filled orders in portfolio
        portfolio = await self._call_sdk(sdk.get_portfolio())
        fills: list[Fill] = []
        for sdk_order in portfolio.orders or []:
            fill = _fill_from_sdk_order(sdk_order)
            if fill:
                fills.append(fill)
        return fills

    async def cancel_all_orders(self, contract_id: str | None = None) -> int:
        """Cancel all open orders, optionally filtered by contract symbol."""
        sdk = await self._client()
        portfolio = await self._call_sdk(sdk.get_portfolio())
        cancelled = 0
        for sdk_order in portfolio.orders or []:
            if sdk_order.status in _TERMINAL_STATUSES:
                continue
            if contract_id and sdk_order.instrument.symbol != contract_id:
                continue
            try:
                await self._call_sdk(sdk.cancel_order(sdk_order.order_id))
                cancelled += 1
            except MarketError:
                logger.warning("Failed to cancel order %s", sdk_order.order_id)
        return cancelled

    # ==================================================================
    # Public.com-specific features (beyond MarketClient ABC)
    # ==================================================================

    async def get_portfolio_raw(self) -> Portfolio:
        """Get the raw SDK Portfolio object (includes fractional positions)."""
        sdk = await self._client()
        return await self._call_sdk(sdk.get_portfolio())

    async def get_history(
        self,
        start: str | None = None,
        end: str | None = None,
        page_size: int | None = None,
        next_token: str | None = None,
    ) -> HistoryResponsePage:
        """Get paginated account transaction history."""
        sdk = await self._client()
        request = (
            HistoryRequest(
                start=start,
                end=end,
                page_size=page_size,
                next_token=next_token,
            )
            if any(v is not None for v in (start, end, page_size, next_token))
            else None
        )
        return await self._call_sdk(sdk.get_history(request))

    async def get_options_chain(self, underlying: str, expiration_date: str) -> OptionChainResponse:
        """Get the full options chain for an underlying symbol and expiration."""
        sdk = await self._client()
        request = OptionChainRequest(
            instrument=OrderInstrument(symbol=underlying, type=SdkInstrumentType.EQUITY),
            expiration_date=expiration_date,
        )
        return await self._call_sdk(sdk.get_option_chain(request))

    async def get_option_expirations(self, symbol: str) -> list[str]:
        """Get available option expiration dates for a symbol."""
        sdk = await self._client()
        request = OptionExpirationsRequest(
            instrument=OrderInstrument(symbol=symbol, type=SdkInstrumentType.EQUITY),
        )
        resp = await self._call_sdk(sdk.get_option_expirations(request))
        return resp.expirations or []

    async def get_option_greeks(self, osi_symbols: list[str]) -> list:
        """Get option Greeks for OSI-normalized option symbols."""
        sdk = await self._client()
        resp = await self._call_sdk(sdk.get_option_greeks(osi_symbols))
        return resp.greeks or []

    async def perform_preflight(self, request: PreflightRequest) -> PreflightResponse:
        """Estimate commission, fees, and buying power impact before placing an order."""
        sdk = await self._client()
        return await self._call_sdk(sdk.perform_preflight_calculation(request))

    async def perform_multileg_preflight(
        self, request: PreflightMultiLegRequest
    ) -> PreflightMultiLegResponse:
        """Estimate impact of a multi-leg options order."""
        sdk = await self._client()
        return await self._call_sdk(sdk.perform_multi_leg_preflight_calculation(request))

    async def place_multileg_order(self, request: MultilegOrderRequest) -> str:
        """Place a multi-leg options order. Returns the order ID."""
        sdk = await self._client()
        new_order = await self._call_sdk(sdk.place_multileg_order(request))
        return new_order.order_id

    async def cancel_and_replace(self, request: CancelAndReplaceRequest) -> str:
        """Atomically cancel an existing order and replace it. Returns new order ID.

        Note: As of 2026-04, cancel-and-replace is supported for crypto
        (quantity-based) and options orders only. Equity support is planned.
        """
        sdk = await self._client()
        new_order = await self._call_sdk(sdk.cancel_and_replace_order(request))
        return new_order.order_id

    async def place_fractional_order(
        self,
        contract_id: str,
        side: Side,
        quantity: Decimal,
        limit_price: Decimal,
    ) -> str:
        """Place an order with fractional share quantity.

        Use this for quantities < 1 share that can't go through the
        standard ``place_order()`` (which requires integer quantities).

        Returns the exchange order ID.
        """
        sdk = await self._client()
        order_id = str(uuid4())
        request = OrderRequest(
            order_id=order_id,
            instrument=OrderInstrument(symbol=contract_id, type=SdkInstrumentType.EQUITY),
            order_side=_side_to_sdk(side),
            order_type=SdkOrderType.LIMIT,
            expiration=OrderExpirationRequest(
                time_in_force=TimeInForce.DAY,
            ),
            quantity=quantity,
            limit_price=limit_price,
        )
        new_order = await self._call_sdk(sdk.place_order(request))
        return new_order.order_id

    async def place_notional_order(
        self,
        contract_id: str,
        side: Side,
        amount_cents: int,
    ) -> str:
        """Place a dollar-amount (notional) order.

        Buys/sells a dollar amount of shares rather than a specific quantity.
        Public.com figures out the quantity based on the current price.

        Returns the exchange order ID.
        """
        sdk = await self._client()
        order_id = str(uuid4())
        request = OrderRequest(
            order_id=order_id,
            instrument=OrderInstrument(symbol=contract_id, type=SdkInstrumentType.EQUITY),
            order_side=_side_to_sdk(side),
            order_type=SdkOrderType.MARKET,
            expiration=OrderExpirationRequest(
                time_in_force=TimeInForce.DAY,
            ),
            amount=_cents_to_decimal(amount_cents),
        )
        new_order = await self._call_sdk(sdk.place_order(request))
        return new_order.order_id

    async def get_batch_quotes(self, symbols: list[str]) -> dict[str, MarketData]:
        """Get quotes for multiple symbols in a single API call.

        Returns a dict mapping symbol -> MarketData.
        """
        sdk = await self._client()
        instruments = [OrderInstrument(symbol=s, type=SdkInstrumentType.EQUITY) for s in symbols]
        quotes = await self._call_sdk(sdk.get_quotes(instruments))
        return {
            q.instrument.symbol: sdk_quote_to_market_data(q, q.instrument.symbol) for q in quotes
        }

    # ------------------------------------------------------------------
    # Order tracking (exposes SDK's AsyncNewOrder lifecycle)
    # ------------------------------------------------------------------

    async def place_order_tracked(
        self,
        order: Order,
        *,
        extended_hours: bool = False,
    ) -> AsyncNewOrder:
        """Place an order and return the SDK's AsyncNewOrder for tracking.

        Unlike ``place_order()`` (which returns a Sibyl Order), this returns
        the SDK's ``AsyncNewOrder`` which supports:
        - ``await new_order.wait_for_fill(timeout=60)``
        - ``await new_order.wait_for_terminal_status(timeout=120)``
        - ``await new_order.subscribe_updates(callback)``
        - ``await new_order.cancel()``
        - ``new_order.order_id``

        Use this when you need to wait for fill confirmation or subscribe
        to status updates.
        """
        sdk = await self._client()
        order_request = build_order_request(order, extended_hours=extended_hours)
        new_order = await self._call_sdk(sdk.place_order(order_request))

        order.exchange_order_id = new_order.order_id
        order.status = OrderStatus.PENDING
        order.updated_at = datetime.now(UTC)
        return new_order

    # ------------------------------------------------------------------
    # Price streaming
    # ------------------------------------------------------------------

    async def subscribe_prices(
        self,
        symbols: list[str],
        callback,
        *,
        polling_frequency_seconds: float = 1.0,
    ) -> str:
        """Subscribe to real-time price updates for symbols.

        The SDK polls quotes at the given frequency and invokes ``callback``
        when a price changes. The callback receives a ``PriceChange`` object
        with ``old_quote``, ``new_quote``, and ``instrument``.

        Args:
            symbols: List of ticker symbols to watch.
            callback: ``async def on_change(price_change: PriceChange)`` or
                sync equivalent.
            polling_frequency_seconds: Polling interval (0.1-60 seconds).

        Returns:
            Subscription ID (use with ``unsubscribe_prices``).
        """
        sdk = await self._client()
        instruments = [OrderInstrument(symbol=s, type=SdkInstrumentType.EQUITY) for s in symbols]
        config = SubscriptionConfig(
            polling_frequency_seconds=polling_frequency_seconds,
        )
        sub_id = await sdk.price_stream.subscribe(
            instruments=instruments,
            callback=callback,
            config=config,
        )
        return sub_id

    async def unsubscribe_prices(self, subscription_id: str) -> bool:
        """Unsubscribe from a price subscription."""
        sdk = await self._client()
        return await sdk.price_stream.unsubscribe(subscription_id)

    async def unsubscribe_all_prices(self) -> None:
        """Unsubscribe from all price subscriptions."""
        sdk = await self._client()
        await sdk.price_stream.unsubscribe_all()

    # ------------------------------------------------------------------
    # Strategy preflight helpers
    # ------------------------------------------------------------------

    async def preflight_credit_spread(
        self,
        symbol: str,
        option_type: str,
        expiration_date: str,
        sell_strike: Decimal,
        buy_strike: Decimal,
        quantity: int = 1,
        limit_price: Decimal = Decimal("0"),
    ) -> PreflightMultiLegResponse:
        """Preflight a credit spread — no OSI symbols needed.

        The SDK auto-builds the legs. For a bear call spread, use
        option_type="CALL" with sell_strike < buy_strike. For a bull put
        spread, use option_type="PUT" with sell_strike > buy_strike.

        Args:
            symbol: Underlying ticker (e.g. "AAPL").
            option_type: "CALL" or "PUT".
            expiration_date: ISO date string (e.g. "2026-12-19").
            sell_strike: Strike price to sell.
            buy_strike: Strike price to buy.
            quantity: Number of contracts.
            limit_price: Credit to receive (positive Decimal).
        """
        sdk = await self._client()
        opt_type = SdkOptionType.CALL if option_type.upper() == "CALL" else SdkOptionType.PUT
        return await self._call_sdk(
            sdk.strategy_preflight.credit_spread(
                symbol=symbol,
                option_type=opt_type,
                expiration_date=expiration_date,
                sell_strike=sell_strike,
                buy_strike=buy_strike,
                quantity=quantity,
                limit_price=limit_price,
            )
        )

    async def preflight_debit_spread(
        self,
        symbol: str,
        option_type: str,
        expiration_date: str,
        buy_strike: Decimal,
        sell_strike: Decimal,
        quantity: int = 1,
        limit_price: Decimal = Decimal("0"),
    ) -> PreflightMultiLegResponse:
        """Preflight a debit spread — no OSI symbols needed.

        For a bull call spread, use option_type="CALL" with
        buy_strike < sell_strike. For a bear put spread, use
        option_type="PUT" with buy_strike > sell_strike.
        """
        sdk = await self._client()
        opt_type = SdkOptionType.CALL if option_type.upper() == "CALL" else SdkOptionType.PUT
        return await self._call_sdk(
            sdk.strategy_preflight.debit_spread(
                symbol=symbol,
                option_type=opt_type,
                expiration_date=expiration_date,
                buy_strike=buy_strike,
                sell_strike=sell_strike,
                quantity=quantity,
                limit_price=limit_price,
            )
        )

    # ------------------------------------------------------------------
    # Instrument discovery
    # ------------------------------------------------------------------

    async def get_all_instruments(
        self,
        type_filter: list[str] | None = None,
        trading_filter: list[str] | None = None,
    ) -> list:
        """Get all tradeable instruments, optionally filtered.

        Note: SDK v0.1.10 has a Pydantic parsing bug with BOND instrument
        details. Unfiltered calls that return bonds will raise
        ``OrderRejectedError``. Use ``type_filter=["EQUITY"]`` to avoid this.

        Args:
            type_filter: Filter by type (e.g. ["EQUITY", "OPTION", "CRYPTO"]).
            trading_filter: Filter by trading status (e.g. ["BUY_AND_SELL"]).
        """
        from public_api_sdk.models import InstrumentsRequest
        from public_api_sdk.models.instrument import Trading

        sdk = await self._client()
        request = None
        if type_filter or trading_filter:
            kwargs: dict = {}
            if type_filter:
                kwargs["type_filter"] = [SdkInstrumentType(t) for t in type_filter]
            if trading_filter:
                kwargs["trading_filter"] = [Trading(t) for t in trading_filter]
            request = InstrumentsRequest(**kwargs)
        resp = await self._call_sdk(sdk.get_all_instruments(request))
        return resp.instruments or []

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """Close the SDK client, cancel subscriptions, and release resources."""
        if self._sdk is not None:
            await self._sdk.close()
            self._sdk = None
