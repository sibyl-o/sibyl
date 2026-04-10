"""Streaming market data integration for LiveTrader.

Wraps LiveTrader with a KalshiWebSocket connection that provides real-time
ticker and fill data. Falls back to REST polling on WS disconnect.

When the WebSocket is connected and healthy, the REST poll interval is
extended (less frequent polling) because real-time price updates arrive
via the ticker channel. On disconnect, the poll interval reverts to normal
and the module attempts reconnection with exponential backoff.

Usage::

    trader = create_streaming_trader(config, ...)
    await trader.run()
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

import structlog.contextvars

logger = logging.getLogger(__name__)


@dataclass
class StreamingConfig:
    """Configuration for streaming market data.

    Attributes:
        enabled: Whether streaming is enabled.
        poll_slowdown_factor: When WS is connected, multiply the REST poll
            interval by this factor (e.g. 3.0 = poll 3x less often).
        max_signals_per_second: Rate limit for processing ticker events
            (prevents CPU overload from rapid-fire ticks).
        subscribe_orderbook: Whether to subscribe to orderbook delta
            channel (more data, more bandwidth).
        reconnect_delay_seconds: Base delay between reconnect attempts.
        max_reconnect_attempts: Give up after this many consecutive failures.
    """

    enabled: bool = False
    poll_slowdown_factor: float = 3.0
    max_signals_per_second: float = 10.0
    subscribe_orderbook: bool = False
    reconnect_delay_seconds: float = 5.0
    max_reconnect_attempts: int = 10
    ws_reboot_interval_seconds: float = 86400.0  # 24h
    ws_dead_alert_seconds: float = 7200.0  # 2h


class StreamingTrader:
    """Enhances LiveTrader with real-time WebSocket data.

    Maintains a WebSocket connection alongside the polling loop.
    When WS is healthy, price updates arrive in real-time and the
    REST poll interval is extended. On disconnect, reverts to
    normal polling with exponential backoff reconnect.

    This is a *wrapper* around LiveTrader, not a replacement. The
    actual trading logic remains in LiveTrader; StreamingTrader
    adds a parallel WebSocket data feed.
    """

    def __init__(
        self,
        live_trader: Any,  # LiveTrader
        ws_client: Any | None = None,  # KalshiWebSocket
        config: StreamingConfig | None = None,
        price_history: Any | None = None,  # PriceHistoryTracker
    ) -> None:
        self._trader = live_trader
        self._ws = ws_client
        self._config = config or StreamingConfig()
        self._price_history = price_history
        self._ws_connected = False
        self._ws_task: asyncio.Task[None] | None = None
        self._reconnect_count = 0
        self._ws_died_at: float | None = None
        self._ws_dead_alerted = False

        # Store original poll interval for restoration
        if hasattr(live_trader, "_config") and hasattr(
            live_trader._config, "poll_interval_seconds"
        ):
            self._base_poll_interval = live_trader._config.poll_interval_seconds
        else:
            self._base_poll_interval = 5.0

        # Rate limiting
        self._last_signal_time = 0.0
        self._signal_interval = 1.0 / max(0.1, self._config.max_signals_per_second)

    @property
    def ws_connected(self) -> bool:
        """Whether the WebSocket connection is currently active."""
        return self._ws_connected

    @property
    def stats(self) -> dict[str, Any]:
        """Proxy to LiveTrader.stats with streaming info appended."""
        base: dict[str, Any] = dict(self._trader.stats)
        base["ws_connected"] = self._ws_connected
        base["ws_reconnect_count"] = self._reconnect_count
        dead_secs = 0.0
        if self._ws_died_at is not None:
            dead_secs = time.monotonic() - self._ws_died_at
        base["ws_dead_seconds"] = dead_secs
        return base

    async def start(self) -> None:
        """Start both LiveTrader and WebSocket connection."""
        await self._trader.start()
        if self._ws is not None:
            self._ws_task = asyncio.create_task(self._ws_loop())
            logger.info("Streaming trader started with WebSocket")
        else:
            logger.info("Streaming trader started without WebSocket (REST-only)")

    async def run(self) -> None:
        """Run the main trading loop (delegates to LiveTrader.run())."""
        await self._trader.run()

    async def stop(self) -> None:
        """Stop both WebSocket and LiveTrader."""
        if self._ws_task is not None:
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
        if self._ws is not None:
            try:
                await self._ws.disconnect()
            except Exception:
                logger.debug("WS disconnect error", exc_info=True)
        await self._trader.stop()

    # ------------------------------------------------------------------
    # WebSocket connection loop
    # ------------------------------------------------------------------

    async def _ws_loop(self) -> None:
        """WebSocket connection loop with reconnect and periodic reboot."""
        assert self._ws is not None  # caller checks before starting loop
        while True:
            try:
                await self._connect_ws()
                self._reconnect_count = 0
                # Successful connect — clear death state
                self._ws_died_at = None
                self._ws_dead_alerted = False
                # Run until disconnect
                await self._ws.run_forever()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.warning("WebSocket error", exc_info=True)

            self._ws_connected = False
            self._restore_poll_interval()

            self._reconnect_count += 1
            if self._reconnect_count > self._config.max_reconnect_attempts:
                # Record when WS "died" (all retries exhausted)
                if self._ws_died_at is None:
                    self._ws_died_at = time.monotonic()

                reboot_s = self._config.ws_reboot_interval_seconds
                if reboot_s <= 0:
                    logger.error(
                        "Max reconnect attempts (%d) exceeded, "
                        "staying in REST mode (reboot disabled)",
                        self._config.max_reconnect_attempts,
                    )
                    break

                logger.warning(
                    "Max reconnect attempts (%d) exceeded, rebooting WS in %.0fs",
                    self._config.max_reconnect_attempts,
                    reboot_s,
                )
                await asyncio.sleep(reboot_s)
                self._reconnect_count = 0
                continue

            # Check dead alert threshold
            if self._ws_died_at is not None:
                dead_secs = time.monotonic() - self._ws_died_at
                alert_threshold = self._config.ws_dead_alert_seconds
                if dead_secs > alert_threshold and not self._ws_dead_alerted:
                    self._ws_dead_alerted = True
                    logger.error(
                        "WebSocket dead for %.0fs (threshold %.0fs)",
                        dead_secs,
                        alert_threshold,
                    )

            delay = self._config.reconnect_delay_seconds * (2 ** min(self._reconnect_count - 1, 5))
            logger.info(
                "Reconnecting in %.1fs (attempt %d)",
                delay,
                self._reconnect_count,
            )
            await asyncio.sleep(delay)

    async def _connect_ws(self) -> None:
        """Connect WebSocket and set up callbacks."""
        assert self._ws is not None  # guaranteed by _ws_loop
        # Register callbacks
        self._ws.on_ticker = self._on_ws_ticker
        self._ws.on_fill = self._on_ws_fill
        self._ws.on_disconnect = self._on_ws_disconnect

        await self._ws.connect()

        # Subscribe to contracts the trader is watching
        contract_ids = getattr(self._trader, "_contract_ids", None)
        if contract_ids is None and hasattr(self._trader, "_config"):
            contract_ids = getattr(self._trader._config, "contract_ids", [])
        contract_ids = contract_ids or []

        if contract_ids:
            await self._ws.subscribe_tickers(list(contract_ids))
            if self._config.subscribe_orderbook:
                await self._ws.subscribe_orderbooks(list(contract_ids))

        self._ws_connected = True
        self._extend_poll_interval()
        logger.info(
            "WebSocket connected, subscribed to %d contracts",
            len(contract_ids),
        )

    # ------------------------------------------------------------------
    # WebSocket callbacks
    # ------------------------------------------------------------------

    def _on_ws_ticker(self, data: Any) -> None:
        """Handle WebSocket ticker update.

        The KalshiWebSocket passes a MarketData object to on_ticker.
        We extract contract_id and yes_price from it.
        """
        # Rate limit
        now = time.monotonic()
        if now - self._last_signal_time < self._signal_interval:
            return
        self._last_signal_time = now

        # Bind trace context for downstream logging
        trace_id = uuid.uuid4().hex[:12]
        contract_id_raw = getattr(data, "contract_id", "") or ""
        structlog.contextvars.bind_contextvars(
            trace_id=trace_id,
            source="ws_ticker",
            contract_id=contract_id_raw,
        )

        # Feed price history
        if self._price_history is not None:
            # KalshiWebSocket on_ticker receives a MarketData named tuple
            contract_id = getattr(data, "contract_id", "") or ""
            yes_price = getattr(data, "yes_price", None)
            volume = getattr(data, "volume", 0) or 0

            if contract_id and yes_price is not None:
                # MarketData.yes_price is already in cents
                price_cents = int(yes_price) if isinstance(yes_price, (int, float)) else 0
                if price_cents > 0:
                    self._price_history.record(
                        contract_id=contract_id,
                        price_cents=price_cents,
                        volume=volume,
                    )

    def _on_ws_fill(self, data: Any) -> None:
        """Handle WebSocket fill notification.

        Fill events are also handled by the normal order polling.
        This callback is supplementary for faster PnL updates.

        Currently logs only — real-time PnL update and position
        adjustment would require parsing the exchange-specific fill
        format and updating the PnL tracker, which risks double-
        counting with the REST poll path.  Left as a log hook for
        observability.
        """
        logger.info("WS fill received: %s", data)

    def _on_ws_disconnect(self) -> None:
        """Handle WebSocket disconnect."""
        self._ws_connected = False
        self._restore_poll_interval()
        logger.warning("WebSocket disconnected, reverting to REST polling")

    # ------------------------------------------------------------------
    # Poll interval management
    # ------------------------------------------------------------------

    def _extend_poll_interval(self) -> None:
        """Extend REST poll interval when WS is providing real-time data."""
        if hasattr(self._trader, "_config") and hasattr(
            self._trader._config, "poll_interval_seconds"
        ):
            new_interval = self._base_poll_interval * self._config.poll_slowdown_factor
            self._trader._config.poll_interval_seconds = new_interval
            logger.info(
                "Extended poll interval to %.1fs (WS active)",
                new_interval,
            )

    def _restore_poll_interval(self) -> None:
        """Restore normal poll interval when WS disconnects."""
        if hasattr(self._trader, "_config") and hasattr(
            self._trader._config, "poll_interval_seconds"
        ):
            self._trader._config.poll_interval_seconds = self._base_poll_interval
            logger.info(
                "Restored poll interval to %.1fs (REST fallback)",
                self._base_poll_interval,
            )
