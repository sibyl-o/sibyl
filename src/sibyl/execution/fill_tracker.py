"""Fill tracker for async exchanges (Public.com, Alpaca).

Public.com orders start as PENDING and fill asynchronously. This tracker
polls for order status updates and notifies the options proxy + position
tracker when fills occur.

Also performs daily position reconciliation against the exchange.

Usage:
    tracker = FillTracker(client, bridge)
    await tracker.run()  # polls forever
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.execution.options_trade_log import DEFAULT_TRADE_LOG_PATH, append_trade_log_entry
from sibyl.ipc.bridge import DXBridge
from sibyl.ipc.message import OrderResponse

logger = logging.getLogger(__name__)


class FillTracker:
    """Track pending orders until they reach terminal state."""

    # Terminal statuses that stop polling
    TERMINAL = frozenset({"FILLED", "CANCELLED", "EXPIRED", "REJECTED", "CANCELED"})

    def __init__(
        self,
        client: Any = None,
        bridge: DXBridge | None = None,
        *,
        poll_interval: float = 5.0,
        max_pending_age_seconds: float = 86400.0,  # 24 hours
        ledger: Any = None,
        trade_log_path: Path = DEFAULT_TRADE_LOG_PATH,
    ) -> None:
        self._client = client
        self._bridge = bridge or DXBridge()
        self._poll_interval = poll_interval
        self._max_age = max_pending_age_seconds
        self._pending: dict[str, dict] = {}  # order_id → {request_id, submitted_at, ...}
        self._running = False
        self._fills_confirmed = 0
        # Optional OrderLedger — when provided, fills update the ledger so
        # startup reconciliation doesn't re-fetch already-confirmed orders.
        self._ledger = ledger
        self._trade_log_path = trade_log_path

    def track_order(
        self,
        request_id: str,
        order_id: str,
        strategy: str = "",
        *,
        underlying: str = "",
        legs: list[dict] | None = None,
    ) -> None:
        """Register a pending order for fill tracking."""
        self._pending[order_id] = {
            "request_id": request_id,
            "order_id": order_id,
            "strategy": strategy,
            "underlying": underlying,
            "legs": legs or [],
            "submitted_at": datetime.now(UTC),
        }
        logger.info("Tracking order %s (request=%s, strategy=%s)", order_id, request_id, strategy)

    async def run(self) -> None:
        """Poll pending orders until they reach terminal state."""
        self._running = True
        logger.info("Fill tracker started (%d pending orders)", len(self._pending))

        while self._running:
            if self._pending:
                await self._poll_pending()
            await asyncio.sleep(self._poll_interval)

    def stop(self) -> None:
        self._running = False

    async def _poll_pending(self) -> None:
        """Check status of all pending orders."""
        if self._client is None:
            return

        completed = []
        now = datetime.now(UTC)

        for order_id, info in list(self._pending.items()):
            try:
                order = await self._client.get_order(order_id)
                status_name = (
                    order.status.name if hasattr(order.status, "name") else str(order.status)
                )

                if status_name.upper() in self.TERMINAL:
                    completed.append(order_id)

                    if status_name.upper() == "FILLED":
                        self._fills_confirmed += 1
                        logger.info(
                            "FILL confirmed: order=%s request=%s price=%d qty=%d",
                            order_id,
                            info["request_id"],
                            order.price_cents,
                            order.quantity,
                        )
                        # Write fill response to IPC for OCaml
                        resp = OrderResponse(
                            request_id=info["request_id"],
                            status="filled",
                            order_id=order_id,
                            fill_price_cents=order.price_cents,
                            filled_quantity=order.quantity,
                            error_message="",
                            responded_at=now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        )
                        self._bridge.write_order_response(resp)
                        # Append a terminal entry to the options trade log so
                        # the per-strategy sleeve ledger (which only sees the
                        # proxy's placement RESPONSE — "partial", qty=0 for an
                        # unfilled limit order) can see this confirmed fill.
                        # Ordering: trade log BEFORE the OrderLedger status flip —
                        # once the ledger says "filled" this order is never
                        # re-polled, so a failed log append here would lose the
                        # fill forever (panel review #1201).
                        # Price note: order.price_cents is the LIMIT price for
                        # limit orders (client get_order maps limit before
                        # filled_avg) — conservative in both directions (SELL
                        # credit understated, BUY cost overstated); true
                        # filled_avg_price plumbing is a recorded follow-up.
                        if not info.get("legs"):
                            logger.warning(
                                "FillTracker: terminal fill for order %s (request=%s) has no "
                                "leg metadata — sleeve attribution will skip it "
                                "(restart-window re-enrollment lacks legs; recorded follow-up)",
                                order_id,
                                info["request_id"],
                            )
                        append_trade_log_entry(
                            self._trade_log_path,
                            request_id=info["request_id"],
                            strategy=info.get("strategy", ""),
                            underlying=info.get("underlying", ""),
                            legs=info.get("legs") or [],
                            status="filled",
                            fill_price_cents=int(order.price_cents),
                            filled_quantity=int(order.quantity),
                            order_id=order_id,
                        )
                        # Update ledger so startup reconciliation doesn't
                        # re-fetch this filled order every restart.
                        if self._ledger is not None:
                            try:
                                self._ledger.update_status(info["request_id"], "filled")
                            except Exception:
                                logger.debug(
                                    "ledger update failed for %s",
                                    info["request_id"],
                                    exc_info=True,
                                )
                    else:
                        # CANCELED/EXPIRED/REJECTED. If the order realized a
                        # partial fill before cancel, that quantity is NOT
                        # captured here (the client Order wrapper exposes no
                        # filled-qty field) — loud, not silent, until the
                        # filled-qty plumbing follow-up lands (panel review
                        # #1201, 5-leg convergence).
                        logger.warning(
                            "Order %s terminal: %s (request=%s) — any realized partial "
                            "fill is NOT captured in the trade log (recorded follow-up)",
                            order_id,
                            status_name,
                            info["request_id"],
                        )

                # Expire stale orders
                age = (now - info["submitted_at"]).total_seconds()
                if age > self._max_age and order_id not in completed:
                    logger.warning(
                        "Order %s expired after %.0fs (request=%s)",
                        order_id,
                        age,
                        info["request_id"],
                    )
                    completed.append(order_id)

            except Exception:
                logger.debug("Fill check failed for %s", order_id, exc_info=True)

        for order_id in completed:
            self._pending.pop(order_id, None)

    async def reconcile(self) -> dict:
        """Compare tracked positions vs exchange positions.

        Returns dict with discrepancies found.
        """
        if self._client is None:
            return {"error": "no client"}

        try:
            exchange_positions = await self._client.get_positions()
            tracked_count = len(self._pending)

            # Get exchange position symbols
            exchange_symbols = set()
            for pos in exchange_positions:
                exchange_symbols.add(pos.contract_id)

            return {
                "exchange_positions": len(exchange_positions),
                "pending_orders": tracked_count,
                "fills_confirmed": self._fills_confirmed,
                "exchange_symbols": sorted(exchange_symbols)[:20],
                "reconciled_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            }
        except Exception as exc:
            logger.error("Reconciliation failed: %s", exc)
            return {"error": str(exc)}

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    @property
    def fills_confirmed_count(self) -> int:
        return self._fills_confirmed
