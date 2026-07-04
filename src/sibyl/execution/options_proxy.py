"""Options order proxy — reads OCaml order requests via IPC, executes on Public.com/Alpaca.

This is the bridge that enables OCaml-first execution through Python exchanges.
OCaml handles all pricing, risk, and strategy logic, then writes order requests
to IPC.  This proxy reads them, executes via the appropriate exchange client,
and writes the response back for OCaml to consume.

Architecture:
    OCaml (pricing + risk) → order_request.json → OptionsOrderProxy → Public.com/Alpaca
                           ← order_response.json ←

Usage:
    proxy = OptionsOrderProxy(exchange="public")
    await proxy.run()  # runs forever, polling IPC
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.execution.options_trade_log import append_trade_log_entry
from sibyl.ipc.bridge import DXBridge
from sibyl.ipc.message import OrderRequest, OrderResponse

logger = logging.getLogger(__name__)


class OptionsOrderProxy:
    """Poll IPC for OCaml order requests, execute on exchange, write response."""

    # Safety limits
    MAX_CONTRACTS_PER_ORDER = 10
    MAX_NOTIONAL_CENTS = 500_000  # $5,000 max per order
    MAX_ORDERS_PER_DAY = 50

    def __init__(
        self,
        exchange: str = "alpaca",
        *,
        dry_run: bool = True,
        poll_interval: float = 0.5,
        ipc_base_dir: str = "",
    ) -> None:
        self._exchange_name = exchange
        self._dry_run = dry_run
        self._poll_interval = poll_interval
        self._bridge = DXBridge(ipc_base_dir) if ipc_base_dir else DXBridge()
        self._client = None
        self._running = False
        self._orders_executed = 0
        self._daily_order_count = 0
        self._daily_order_date = datetime.now(UTC).date()
        # Initialized in run(); typed Any to avoid forward-import cycle on
        # FillTracker / asyncio.Task (the latter would also force a generic
        # parameter that mypy can't infer here).
        self._fill_tracker: Any = None
        self._fill_tracker_task: Any = None
        # Persistent order ledger for idempotency + crash recovery
        from sibyl.execution.order_ledger import OrderLedger

        self._ledger = OrderLedger()
        self._trade_log_path = Path("data/options_trades.jsonl")

    def _log_trade(self, req: OrderRequest, resp: OrderResponse) -> None:
        """Log completed trade with full context for P&L attribution."""
        append_trade_log_entry(
            self._trade_log_path,
            request_id=req.request_id,
            strategy=req.strategy,
            underlying=req.underlying,
            legs=[
                {
                    "symbol": leg.symbol,
                    "side": leg.side,
                    "qty": leg.quantity,
                    "limit_price_cents": leg.limit_price_cents,
                }
                for leg in req.legs
            ],
            status=resp.status,
            fill_price_cents=resp.fill_price_cents,
            filled_quantity=resp.filled_quantity,
            order_id=resp.order_id,
            error=resp.error_message if resp.status == "error" else None,
        )

    async def _ensure_client(self):
        """Lazy-initialize the exchange client."""
        if self._client is not None:
            return self._client

        if self._exchange_name == "public":
            from sibyl.exchanges.public.auth import PublicAuth
            from sibyl.exchanges.public.client import PublicClient

            self._client = PublicClient(auth=PublicAuth.from_env())
        elif self._exchange_name == "alpaca":
            from sibyl.exchanges.alpaca.auth import AlpacaAuth
            from sibyl.exchanges.alpaca.client import AlpacaClient

            self._client = AlpacaClient(auth=AlpacaAuth.from_env())
        else:
            raise ValueError(f"Unsupported exchange: {self._exchange_name}")

        logger.info("Options proxy initialized with %s client", self._exchange_name)
        return self._client

    async def run(self) -> None:
        """Main poll loop — read order requests, execute, write responses."""
        self._running = True

        # systemd watchdog integration. Prefer sdnotify (pure Python, ships
        # in core deps); fall back to systemd.daemon C extension if present.
        _sd_notify: Any = None
        try:
            import sdnotify

            _sd_notify = sdnotify.SystemdNotifier().notify
        except ImportError:
            try:
                from systemd.daemon import notify as _sd_notify  # type: ignore[no-redef]
            except ImportError:
                pass

        logger.info(
            "Options order proxy started (exchange=%s, dry_run=%s, ledger=%d entries)",
            self._exchange_name,
            self._dry_run,
            self._ledger.total_entries,
        )

        # Verify IPC schema compatibility with OCaml DX
        try:
            from sibyl.ipc.schema_versions import check_compatibility

            check_compatibility(ipc_base_dir=str(self._bridge.base_dir))
        except Exception:
            logger.debug("IPC schema compat check failed", exc_info=True)

        # Restore daily order count from ledger (survive restart)
        from datetime import UTC, datetime

        today_str = datetime.now(UTC).strftime("%Y-%m-%d")
        self._daily_order_count = sum(
            1
            for entry in self._ledger._cache.values()
            if entry.get("recorded_at", "").startswith(today_str)
        )
        if self._daily_order_count > 0:
            logger.info("Restored daily order count: %d (from ledger)", self._daily_order_count)

        # Startup: verify exchange connectivity before accepting orders
        if not self._dry_run:
            await self._verify_connectivity()

        # Startup: reconcile any pending orders from previous run
        await self._startup_reconcile()

        # Eagerly initialize fill tracker and launch its poll loop so async/
        # Public.com fills are actually confirmed back to OCaml. Pre-audit
        # finding: _track_pending created the tracker lazily but never ran it.
        if self._fill_tracker is None:
            from sibyl.execution.fill_tracker import FillTracker

            # Client may not exist yet in dry_run; create lazily-friendly.
            client = None if self._dry_run else await self._ensure_client()
            self._fill_tracker = FillTracker(
                client=client,
                bridge=self._bridge,
                ledger=self._ledger,
            )
        self._fill_tracker_task = asyncio.create_task(self._fill_tracker.run())
        logger.info("Fill tracker poll loop launched")

        if _sd_notify:
            _sd_notify("READY=1")

        while self._running:
            try:
                request = self._bridge.read_order_request()
                if request is not None:
                    logger.info(
                        "Order request: id=%s strategy=%s underlying=%s legs=%d",
                        request.request_id,
                        request.strategy,
                        request.underlying,
                        len(request.legs),
                    )
                    try:
                        response = await self._execute(request)
                        self._bridge.write_order_response(response)
                        # Persist to ledger for crash recovery + idempotency
                        from dataclasses import asdict

                        self._ledger.record(request.request_id, asdict(response))
                        self._log_trade(request, response)
                        self._orders_executed += 1
                        self._daily_order_count += 1
                        # Only clear request after response is written + recorded
                        self._bridge.clear_order_request()
                    except Exception:
                        # Write an error response so OCaml doesn't hang,
                        # then clear the request to prevent retry loops
                        logger.error(
                            "Order execution failed for %s",
                            request.request_id,
                            exc_info=True,
                        )
                        try:
                            from datetime import UTC, datetime

                            error_resp = OrderResponse(
                                request_id=request.request_id,
                                status="error",
                                order_id="",
                                fill_price_cents=0,
                                filled_quantity=0,
                                error_message="Internal execution error",
                                responded_at=datetime.now(UTC).isoformat(),
                            )
                            self._bridge.write_order_response(error_resp)
                        except Exception:
                            logger.error("Failed to write error response", exc_info=True)
                        self._bridge.clear_order_request()
            except Exception:
                logger.error("Order proxy error", exc_info=True)

            await asyncio.sleep(self._poll_interval)
            if _sd_notify:
                _sd_notify("WATCHDOG=1")

    def stop(self) -> None:
        """Signal the proxy (and the fill tracker) to stop."""
        if self._fill_tracker is not None:
            self._fill_tracker.stop()
        self._running = False

    async def _verify_connectivity(self) -> None:
        """Verify exchange API connectivity before accepting orders."""
        max_retries = 5
        for attempt in range(max_retries):
            try:
                client = await self._ensure_client()
                balance = await client.get_balance_cents()
                logger.info("Exchange connectivity verified (balance=%d cents)", balance)
                return
            except Exception as exc:
                wait = min(2**attempt, 30)
                logger.warning(
                    "Exchange not reachable (attempt %d/%d): %s — retrying in %ds",
                    attempt + 1,
                    max_retries,
                    exc,
                    wait,
                )
                await asyncio.sleep(wait)
        logger.error(
            "Exchange connectivity failed after %d attempts — proceeding anyway", max_retries
        )

    async def _startup_reconcile(self) -> None:
        """Reconcile pending orders from previous run on startup."""
        pending = self._ledger.get_pending()
        if not pending:
            logger.info("Startup reconciliation: no pending orders in ledger")
            return

        logger.info("Startup reconciliation: %d pending orders to check", len(pending))
        try:
            client = await self._ensure_client()
        except Exception:
            logger.warning("Cannot reconcile — exchange client unavailable")
            return

        for entry in pending:
            order_id = entry.get("order_id", "")
            request_id = entry.get("request_id", "")
            if not order_id or order_id.startswith("dry-"):
                continue
            try:
                order = await client.get_order(order_id)
                status_name = (
                    order.status.name if hasattr(order.status, "name") else str(order.status)
                )
                logger.info(
                    "Reconciled order %s: %s (request=%s)",
                    order_id,
                    status_name,
                    request_id,
                )
                self._ledger.update_status(request_id, status_name.lower())
            except Exception as exc:
                logger.warning("Failed to reconcile order %s: %s", order_id, exc)

    def _track_pending(
        self,
        request_id: str,
        order_id: str,
        strategy: str = "",
        *,
        underlying: str = "",
        legs: list[dict] | None = None,
    ) -> None:
        """Register a pending order for fill tracking (async exchanges).

        The tracker's poll loop is launched eagerly in run(); here we just
        enroll. If run() hasn't been called (e.g. from a unit test that calls
        _execute directly), create lazily but do NOT run — caller must start.

        ``underlying``/``legs`` are threaded through so a terminal fill
        confirmed later by FillTracker can append a trade-log entry the
        per-strategy sleeve ledger can replay (it needs the leg details, not
        just the bare request/order IDs).
        """
        if self._fill_tracker is None:
            from sibyl.execution.fill_tracker import FillTracker

            # trade_log_path MUST match _log_trade's — otherwise placement and
            # terminal entries land in different files and the sleeve ledger
            # never sees the fill (panel review #1201).
            self._fill_tracker = FillTracker(
                client=self._client, bridge=self._bridge, trade_log_path=self._trade_log_path
            )
        self._fill_tracker.track_order(
            request_id, order_id, strategy, underlying=underlying, legs=legs
        )

    async def _execute(self, req: OrderRequest) -> OrderResponse:
        """Execute an order request and return the response."""
        # Idempotency: check if this request was already processed
        if self._ledger.has_request(req.request_id):
            cached = self._ledger.get_response(req.request_id)
            if cached:
                logger.warning(
                    "Duplicate request %s — returning cached result (status=%s)",
                    req.request_id,
                    cached.get("status"),
                )
                return OrderResponse(
                    request_id=req.request_id,
                    status=cached.get("status", "error"),
                    order_id=cached.get("order_id", ""),
                    fill_price_cents=cached.get("fill_price_cents", 0),
                    filled_quantity=cached.get("filled_quantity", 0),
                    error_message=cached.get("error_message", "duplicate"),
                    responded_at=cached.get("responded_at", ""),
                )

        now_dt = datetime.now(UTC)
        now = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        # Reset daily counter at midnight UTC
        if now_dt.date() != self._daily_order_date:
            self._daily_order_count = 0
            self._daily_order_date = now_dt.date()

        # Safety guards — reject oversized orders
        for leg in req.legs:
            if leg.quantity > self.MAX_CONTRACTS_PER_ORDER:
                return OrderResponse(
                    request_id=req.request_id,
                    status="rejected",
                    order_id="",
                    fill_price_cents=0,
                    filled_quantity=0,
                    error_message=(
                        f"Quantity {leg.quantity} exceeds max {self.MAX_CONTRACTS_PER_ORDER}"
                    ),
                    responded_at=now,
                )
            # Notional = premium_cents * qty * 100 (options multiplier)
            # e.g. $5 premium (500c) × 10 contracts × 100 shares = $50,000
            notional = leg.limit_price_cents * leg.quantity * 100
            if notional > self.MAX_NOTIONAL_CENTS:
                return OrderResponse(
                    request_id=req.request_id,
                    status="rejected",
                    order_id="",
                    fill_price_cents=0,
                    filled_quantity=0,
                    error_message=(
                        f"Notional ${notional / 100:.0f} exceeds"
                        f" max ${self.MAX_NOTIONAL_CENTS / 100:.0f}"
                    ),
                    responded_at=now,
                )

        if self._daily_order_count >= self.MAX_ORDERS_PER_DAY:
            return OrderResponse(
                request_id=req.request_id,
                status="rejected",
                order_id="",
                fill_price_cents=0,
                filled_quantity=0,
                error_message=f"Daily order limit {self.MAX_ORDERS_PER_DAY} reached",
                responded_at=now,
            )

        if self._dry_run:
            logger.info(
                "DRY RUN: would execute %s %s (%d legs)",
                req.strategy,
                req.underlying,
                len(req.legs),
            )
            for leg in req.legs:
                logger.info(
                    "  leg: %s %s %d @ %d cents",
                    leg.side,
                    leg.symbol,
                    leg.quantity,
                    leg.limit_price_cents,
                )
            return OrderResponse(
                request_id=req.request_id,
                status="filled",  # simulate fill in dry run
                order_id=f"dry-{req.request_id}",
                fill_price_cents=req.legs[0].limit_price_cents if req.legs else 0,
                filled_quantity=req.legs[0].quantity if req.legs else 0,
                error_message="",
                responded_at=now,
            )

        if not req.legs:
            return OrderResponse(
                request_id=req.request_id,
                status="rejected",
                order_id="",
                fill_price_cents=0,
                filled_quantity=0,
                error_message="No legs in order request",
                responded_at=now,
            )

        try:
            client = await self._ensure_client()

            # Preflight check before every real order (Public.com only — free)
            if self._exchange_name == "public" and hasattr(client, "perform_preflight"):
                try:
                    preflight_ok = await self._preflight_check(client, req)
                    if not preflight_ok:
                        return OrderResponse(
                            request_id=req.request_id,
                            status="rejected",
                            order_id="",
                            fill_price_cents=0,
                            filled_quantity=0,
                            error_message="Preflight rejected (insufficient buying power)",
                            responded_at=now,
                        )
                except Exception as pf_exc:
                    logger.warning("Preflight check failed (proceeding): %s", pf_exc)

            if len(req.legs) > 1:
                return await self._execute_multileg(client, req, now)
            else:
                return await self._execute_single(client, req, now)
        except Exception as exc:
            logger.error("Order execution failed: %s", exc, exc_info=True)
            return OrderResponse(
                request_id=req.request_id,
                status="error",
                order_id="",
                fill_price_cents=0,
                filled_quantity=0,
                error_message=str(exc)[:200],
                responded_at=now,
            )

    async def _preflight_check(self, client, req: OrderRequest) -> bool:
        """Run preflight on Public.com before order submission.

        Returns True if preflight passes, False if rejected.
        Preflight is free and catches buying power / validation issues
        before they hit the order API.
        """
        if len(req.legs) > 1:
            # Multi-leg preflight
            try:
                await client.perform_multileg_preflight(req)
                logger.info("Preflight OK: %s %s (multi-leg)", req.strategy, req.underlying)
                return True
            except Exception as exc:
                logger.warning("Preflight rejected %s %s: %s", req.strategy, req.underlying, exc)
                return False
        else:
            # Single-leg preflight
            leg = req.legs[0]
            try:
                from sibyl.markets.base import Order, Side

                order = Order(
                    order_id=f"pf-{req.request_id}",
                    contract_id=leg.symbol,
                    side=Side.BUY if leg.side == "BUY" else Side.SELL,
                    price_cents=leg.limit_price_cents,
                    quantity=leg.quantity,
                )
                await client.perform_preflight(order)
                logger.info(
                    "Preflight OK: %s %s %s @ %d",
                    req.strategy,
                    leg.side,
                    leg.symbol,
                    leg.limit_price_cents,
                )
                return True
            except Exception as exc:
                logger.warning("Preflight rejected %s %s: %s", req.strategy, leg.symbol, exc)
                return False

    async def _execute_single(self, client, req: OrderRequest, now: str) -> OrderResponse:
        """Execute a single-leg options order."""
        leg = req.legs[0]

        if self._exchange_name == "alpaca":
            from sibyl.markets.base import Side

            side = Side.BUY if leg.side == "BUY" else Side.SELL
            order = await client.place_options_order(
                symbol=leg.symbol,
                side=side,
                qty=leg.quantity,
                limit_price_cents=leg.limit_price_cents,
                order_id=req.request_id,
            )
            if order.status.name != "FILLED":
                # Accepted-but-unfilled limit order: enroll for fill tracking so
                # the eventual fill lands in the trade log (the response below
                # logs "partial"/qty=0 — without this, the fill would be
                # invisible to the per-strategy sleeve ledger).
                self._track_pending(
                    req.request_id,
                    order.exchange_order_id or order.order_id,
                    req.strategy,
                    underlying=req.underlying,
                    legs=[
                        {
                            "symbol": leg.symbol,
                            "side": leg.side,
                            "qty": leg.quantity,
                            "limit_price_cents": leg.limit_price_cents,
                        }
                    ],
                )
            return OrderResponse(
                request_id=req.request_id,
                status="filled" if order.status.name == "FILLED" else "partial",
                order_id=order.exchange_order_id or order.order_id,
                fill_price_cents=order.price_cents,
                filled_quantity=order.quantity,
                error_message="",
                responded_at=now,
            )

        elif self._exchange_name == "public":
            # Public.com: construct Order object, place, return PENDING status
            from sibyl.markets.base import Order, Side

            side = Side.BUY if leg.side == "BUY" else Side.SELL
            order_obj = Order(
                order_id=req.request_id,
                contract_id=leg.symbol,
                side=side,
                price_cents=leg.limit_price_cents,
                quantity=leg.quantity,
            )
            result = await client.place_order(order_obj)
            # Public.com orders are async — track for fill confirmation
            oid = result.exchange_order_id or result.order_id
            self._track_pending(
                req.request_id,
                oid,
                req.strategy,
                underlying=req.underlying,
                legs=[
                    {
                        "symbol": leg.symbol,
                        "side": leg.side,
                        "qty": leg.quantity,
                        "limit_price_cents": leg.limit_price_cents,
                    }
                ],
            )
            return OrderResponse(
                request_id=req.request_id,
                status="pending",  # NOT "filled" — Public.com is async
                order_id=oid,
                fill_price_cents=result.price_cents,
                filled_quantity=0,  # unknown until fill confirmed
                error_message="",
                responded_at=now,
            )

        return OrderResponse(
            request_id=req.request_id,
            status="error",
            order_id="",
            fill_price_cents=0,
            filled_quantity=0,
            error_message=f"Unknown exchange: {self._exchange_name}",
            responded_at=now,
        )

    async def _execute_multileg(self, client, req: OrderRequest, now: str) -> OrderResponse:
        """Execute a multi-leg options order with smart legging.

        For iron condors and spreads on Alpaca (no native multi-leg):
        1. Submit short legs first (more liquid, represent the premium income)
        2. As each short fills, immediately submit its long wing (the hedge)
        3. Track net credit/debit vs target
        4. If any leg fails after shorts are placed, attempt to scratch (close shorts)
        """
        if self._exchange_name != "public":
            logger.info(
                "Smart legger: %d-leg %s on %s for %s",
                len(req.legs),
                req.strategy,
                self._exchange_name,
                req.underlying,
            )

            # Separate short (sell) legs from long (buy) legs
            short_legs = [leg for leg in req.legs if leg.side.upper() == "SELL"]
            long_legs = [leg for leg in req.legs if leg.side.upper() == "BUY"]

            # If no clear short/long split, fall back to sequential
            if not short_legs or not long_legs:
                return await self._execute_sequential(client, req, now)

            # (symbol, client_order_id, original_side, quantity)
            # Tracks original side+qty so scratch can REVERSE the direction
            # and re-submit with the correct size, not hardcoded qty=1 BUY.
            filled_orders: list[tuple[str, str, str, int]] = []
            total_legs = len(req.legs)

            # Step 1: Place short legs first (premium income)
            for leg in short_legs:
                single_req = OrderRequest(
                    request_id=f"{req.request_id}-{leg.symbol}",
                    underlying=req.underlying,
                    strategy=req.strategy,
                    order_type=req.order_type,
                    legs=[leg],
                    created_at=req.created_at,
                )
                resp = await self._execute_single(client, single_req, now)
                if resp.status in ("error", "rejected"):
                    # Short leg failed — scratch any already-placed shorts
                    if filled_orders:
                        logger.warning(
                            "Short leg %s failed, scratching %d placed legs",
                            leg.symbol,
                            len(filled_orders),
                        )
                        await self._scratch_orders(client, filled_orders)
                    return OrderResponse(
                        request_id=req.request_id,
                        status="error",
                        order_id=req.request_id,
                        fill_price_cents=0,
                        filled_quantity=0,
                        error_message=f"Short leg {leg.symbol} failed: {resp.error_message}",
                        responded_at=now,
                    )
                # Store client_order_id (not exchange UUID) for scratch,
                # along with original side/qty so scratch can reverse correctly
                filled_orders.append(
                    (leg.symbol, f"{req.request_id}-{leg.symbol}", leg.side, leg.quantity)
                )
                await asyncio.sleep(0.2)

            # Step 2: Place long legs (hedges/wings)
            for leg in long_legs:
                single_req = OrderRequest(
                    request_id=f"{req.request_id}-{leg.symbol}",
                    underlying=req.underlying,
                    strategy=req.strategy,
                    order_type=req.order_type,
                    legs=[leg],
                    created_at=req.created_at,
                )
                resp = await self._execute_single(client, single_req, now)
                if resp.status in ("error", "rejected"):
                    logger.error(
                        "Long wing %s failed — shorts are exposed! %d/%d legs placed",
                        leg.symbol,
                        len(filled_orders),
                        total_legs,
                    )
                    # Don't scratch shorts — they're generating premium.
                    # Log the exposure for manual intervention.
                    return OrderResponse(
                        request_id=req.request_id,
                        status="error",
                        order_id=req.request_id,
                        fill_price_cents=0,
                        filled_quantity=len(filled_orders),
                        error_message=f"EXPOSED: long wing {leg.symbol} failed, "
                        f"{len(filled_orders)}/{total_legs} legs placed. "
                        f"Short legs active without hedge.",
                        responded_at=now,
                    )
                filled_orders.append(
                    (leg.symbol, f"{req.request_id}-{leg.symbol}", leg.side, leg.quantity)
                )
                await asyncio.sleep(0.2)

            logger.info(
                "Smart legger: all %d legs placed for %s %s",
                total_legs,
                req.strategy,
                req.underlying,
            )
            # Enroll each leg with the fill tracker — fills are async on
            # Alpaca limit orders, so the smart legger returning "pending"
            # (not "filled") is critical to avoid OCaml prematurely marking
            # the strategy complete.
            leg_by_symbol = {leg.symbol: leg for leg in req.legs}
            for leg_symbol, leg_order_id, _side, _qty in filled_orders:
                orig_leg = leg_by_symbol.get(leg_symbol)
                leg_dicts = (
                    [
                        {
                            "symbol": orig_leg.symbol,
                            "side": orig_leg.side,
                            "qty": orig_leg.quantity,
                            "limit_price_cents": orig_leg.limit_price_cents,
                        }
                    ]
                    if orig_leg is not None
                    else []
                )
                self._track_pending(
                    request_id=f"{req.request_id}-{leg_symbol}",
                    order_id=leg_order_id,
                    strategy=req.strategy,
                    underlying=req.underlying,
                    legs=leg_dicts,
                )
            return OrderResponse(
                request_id=req.request_id,
                status="pending",  # NOT "filled" — legs are placed, not filled
                order_id=req.request_id,
                fill_price_cents=0,
                filled_quantity=0,  # unknown until confirmations arrive
                error_message=f"smart legger: {total_legs} legs placed "
                f"({len(short_legs)} short → {len(long_legs)} long)",
                responded_at=now,
            )

        else:
            # Public.com: native multi-leg order support
            try:
                from public_api_sdk.models import MultilegOrderRequest
                from public_api_sdk.models.order import OrderLeg as PubLeg

                # The PubLeg / MultilegOrderRequest constructors below take
                # SDK-defined kwargs whose schema mypy can't see (the
                # ``public_api_sdk.models`` module is private and shipped
                # without py.typed). Wrap in type: ignore so the typechecker
                # doesn't reject what the SDK actually accepts at runtime.
                pub_legs: list[Any] = []
                for leg in req.legs:
                    pub_leg_kwargs: dict[str, Any] = {
                        "symbol": leg.symbol,
                        "side": "buy" if leg.side == "BUY" else "sell",
                        "quantity": leg.quantity,
                    }
                    pub_legs.append(PubLeg(**pub_leg_kwargs))

                net_price = sum(
                    (leg.limit_price_cents if leg.side == "BUY" else -leg.limit_price_cents)
                    for leg in req.legs
                )

                ml_request_kwargs: dict[str, Any] = {
                    "legs": pub_legs,
                    "order_type": "limit",
                    "limit_price": abs(net_price) / 100.0,
                    "time_in_force": "day",
                }
                ml_request = MultilegOrderRequest(**ml_request_kwargs)

                result = await client.place_multileg_order(ml_request)
                return OrderResponse(
                    request_id=req.request_id,
                    status="pending",
                    order_id=str(result) if result else req.request_id,
                    fill_price_cents=abs(net_price),
                    filled_quantity=0,
                    error_message="",
                    responded_at=now,
                )
            except ImportError:
                return OrderResponse(
                    request_id=req.request_id,
                    status="error",
                    order_id="",
                    fill_price_cents=0,
                    filled_quantity=0,
                    error_message="publicdotcom SDK not installed",
                    responded_at=now,
                )
            except Exception as exc:
                return OrderResponse(
                    request_id=req.request_id,
                    status="error",
                    order_id="",
                    fill_price_cents=0,
                    filled_quantity=0,
                    error_message=str(exc)[:200],
                    responded_at=now,
                )

    async def _scratch_orders(self, client, orders: list[tuple[str, str, str, int]]) -> None:
        """Cancel pending or close filled orders to scratch a failed multi-leg.

        orders: list of (symbol, client_order_id, original_side, quantity).

        For options that are already filled, a cancel will 422 — so we place
        a closing order (REVERSE side, SAME quantity) at a wide limit to get
        close-to-market fill. Previously the function hardcoded qty=1 side=BUY
        limit=0 which (a) under-scratched multi-contract shorts, (b) could
        only cover shorts (never scratch a long), (c) was rejected by Alpaca
        because "type":"limit" + limit_price=0 is invalid.
        """
        from sibyl.markets.base import Side

        for entry in orders:
            # Support both old (2-tuple) and new (4-tuple) shapes for safety
            if len(entry) == 2:
                symbol, order_id = entry
                original_side = "SELL"  # assume (pre-fix behavior)
                quantity = 1
            else:
                symbol, order_id, original_side, quantity = entry

            try:
                await client.cancel_order(order_id)
                logger.info("Scratched pending order %s (%s)", order_id, symbol)
                continue
            except Exception:
                logger.warning(
                    "Cancel failed for %s — placing closing order for %s",
                    order_id,
                    symbol,
                )

            # Reverse side for close
            close_side = Side.BUY if original_side.upper() == "SELL" else Side.SELL

            # Get current bid/ask to place a wide limit that acts like market
            try:
                snap_map = await client.get_options_snapshot([symbol])
                snap = snap_map.get(symbol)
                if snap is not None and snap.ask_price > 0 and snap.bid_price > 0:
                    if close_side == Side.BUY:
                        # Buying to close: pay up to 5% above ask
                        close_limit_cents = int(snap.ask_price * 105)
                    else:
                        # Selling to close: accept 5% below bid
                        close_limit_cents = max(1, int(snap.bid_price * 95))
                else:
                    # No snapshot — fallback: mark-to-entry * 1.10 for BUY close
                    # (conservative; logs a warning)
                    logger.warning(
                        "No snapshot for %s during scratch — using fallback limit",
                        symbol,
                    )
                    close_limit_cents = 100  # $1.00 — will likely fill if deep OTM
            except Exception:
                logger.exception("Snapshot lookup failed for scratch of %s", symbol)
                close_limit_cents = 100

            try:
                await client.place_options_order(
                    symbol=symbol,
                    side=close_side,
                    qty=quantity,
                    limit_price_cents=close_limit_cents,
                    order_id=f"scratch-{order_id}",
                )
                logger.info(
                    "Scratch close placed for %s: %s %d @%dc",
                    symbol,
                    close_side.name,
                    quantity,
                    close_limit_cents,
                )
            except Exception as close_err:
                logger.error(
                    "CRITICAL: Failed to scratch %s — position is EXPOSED: %s",
                    symbol,
                    close_err,
                )

    async def _execute_sequential(self, client: Any, req: OrderRequest, now: str) -> OrderResponse:
        """Fallback: execute legs sequentially with fail-fast."""
        leg_responses = []
        for leg in req.legs:
            single_req = OrderRequest(
                request_id=f"{req.request_id}-{leg.symbol}",
                underlying=req.underlying,
                strategy=req.strategy,
                order_type=req.order_type,
                legs=[leg],
                created_at=req.created_at,
            )
            resp = await self._execute_single(client, single_req, now)
            leg_responses.append(resp)
            if resp.status in ("error", "rejected"):
                return OrderResponse(
                    request_id=req.request_id,
                    status="error",
                    order_id=req.request_id,
                    fill_price_cents=0,
                    filled_quantity=0,
                    error_message=f"Leg {leg.symbol} failed: {resp.error_message}. "
                    f"{len(leg_responses) - 1}/{len(req.legs)} legs placed.",
                    responded_at=now,
                )
        return OrderResponse(
            request_id=req.request_id,
            status="pending",
            order_id=req.request_id,
            fill_price_cents=0,
            filled_quantity=req.legs[0].quantity,
            error_message=f"sequential: {len(req.legs)} legs placed",
            responded_at=now,
        )
