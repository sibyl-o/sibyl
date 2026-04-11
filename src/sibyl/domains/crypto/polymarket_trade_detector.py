"""WebSocket-based real-time trade detection for Polymarket copy trading.

Subscribes to market channels via Polymarket's WebSocket API. When a
``last_trade_price`` event arrives for a watched market, it fires a REST
``/trades`` check against candidate leader wallets to confirm who traded.

This eliminates polling latency entirely — detection drops from 5-30s
(REST polling) to ~200ms (WS event → REST confirm).

Hybrid detection pipeline:
    WS last_trade_price event for market X
      → Any tracked leader has position in market X? (in-memory lookup)
      → If yes: asyncio.gather([check_trades(leader) for leader in candidates])
      → If new trade: generate signal immediately (~200ms total)
      → Fallback: REST polling every 5s catches anything WS missed
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sibyl.domains.crypto.polymarket_wallet_monitor import (
    LeaderProfile,
    LeaderSignal,
    TradeEvent,
    _parse_epoch,
)

logger = logging.getLogger(__name__)

POLYMARKET_DATA_API = "https://data-api.polymarket.com"
WS_BASE_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


@dataclass
class TradeDetectorConfig:
    """Configuration for the WebSocket-based trade detector."""

    max_concurrent_confirms: int = 5
    request_timeout_s: float = 5.0
    reconnect_delay_s: float = 3.0
    max_reconnect_attempts: int = 10
    stale_event_threshold_s: float = 30.0


class PolymarketTradeDetector:
    """WebSocket-based real-time trade detection for copy trading.

    Maintains a set of "watched markets" = markets where tracked leaders
    have open positions. Subscribes to those markets via the Polymarket
    WebSocket. On trade events, confirms which leader traded via REST.
    """

    def __init__(
        self,
        config: TradeDetectorConfig | None = None,
        on_signal: Callable[[LeaderSignal], None] | None = None,
        on_trade_event: Callable[[TradeEvent], None] | None = None,
    ):
        self.config = config or TradeDetectorConfig()
        self.on_signal = on_signal
        self.on_trade_event = on_trade_event

        # market_token_id -> set of wallets with positions in that market
        self._market_leaders: dict[str, set[str]] = {}
        # wallet -> LeaderProfile
        self._leaders: dict[str, LeaderProfile] = {}
        # Dedup: trade_id set, bounded to prevent memory leak in 24/7 service
        self._seen_trade_ids: set[str] = set()
        self._MAX_SEEN_IDS = 50_000
        # wallet -> last trade epoch (int, not string)
        self._last_seen_trade: dict[str, int] = {}

        self._ws: Any = None
        self._running = False
        self._client: Any = None
        self._semaphore = asyncio.Semaphore(self.config.max_concurrent_confirms)

        # Stats
        self.ws_events_received = 0
        self.trades_detected = 0
        self.false_positives = 0

    def update_watched_markets(
        self,
        leaders: dict[str, LeaderProfile],
        leader_positions: dict[str, set[str]],
    ) -> None:
        """Update which markets to watch and which leaders have positions.

        Args:
            leaders: wallet -> LeaderProfile
            leader_positions: wallet -> set of token_ids the leader holds
        """
        self._leaders = dict(leaders)
        self._market_leaders.clear()
        for wallet, token_ids in leader_positions.items():
            for token_id in token_ids:
                if token_id not in self._market_leaders:
                    self._market_leaders[token_id] = set()
                self._market_leaders[token_id].add(wallet)
        logger.info(
            "Watching %d markets across %d leaders",
            len(self._market_leaders),
            len(leaders),
        )

    async def _get_client(self):
        """Lazy HTTP client initialization."""
        if self._client is None:
            import httpx

            self._client = httpx.AsyncClient(timeout=self.config.request_timeout_s)
        return self._client

    async def _confirm_leader_trade(
        self,
        wallet: str,
        profile: LeaderProfile,
        trigger_token_id: str,
    ) -> list[TradeEvent]:
        """Check /trades for a specific leader after a WS trigger.

        Returns list of new TradeEvents found.
        """
        events: list[TradeEvent] = []
        try:
            async with self._semaphore:
                client = await self._get_client()
                url = f"{POLYMARKET_DATA_API}/trades?user={wallet}&limit=5"
                resp = await client.get(url)
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            logger.debug("Trade confirm failed for %s: %s", wallet[:10], e)
            return events

        if not isinstance(data, list):
            data = data.get("data", data.get("trades", []))

        for trade in data:
            trade_id = str(trade.get("id", trade.get("tradeId", "")))
            if not trade_id or trade_id in self._seen_trade_ids:
                continue

            raw_ts = trade.get("timestamp", trade.get("created_at", ""))
            ts_epoch = _parse_epoch(raw_ts)
            last_epoch = self._last_seen_trade.get(wallet, 0)
            if last_epoch and ts_epoch and ts_epoch <= last_epoch:
                continue

            token_id = trade.get("tokenId", trade.get("asset_id", ""))
            side = trade.get("side", "BUY")
            size = int(float(trade.get("size", trade.get("amount", 0))))
            price = float(trade.get("price", 0))
            price_cents = int(price * 100) if price < 1.0 else int(price)

            self._seen_trade_ids.add(trade_id)
            event = TradeEvent(
                trade_id=trade_id,
                wallet=wallet,
                token_id=token_id,
                side=side,
                size=size,
                price_cents=max(1, min(99, price_cents)),
                timestamp=str(raw_ts),
                market_slug=trade.get("market_slug", ""),
            )
            events.append(event)

        if events:
            newest = max(events, key=lambda e: _parse_epoch(e.timestamp))
            self._last_seen_trade[wallet] = _parse_epoch(newest.timestamp)

        # Evict oldest entries if dedup set is too large
        if len(self._seen_trade_ids) > self._MAX_SEEN_IDS:
            to_keep = list(self._seen_trade_ids)[-self._MAX_SEEN_IDS // 2 :]
            self._seen_trade_ids = set(to_keep)

        return events

    def _build_signal_from_event(self, event: TradeEvent, profile: LeaderProfile) -> LeaderSignal:
        """Convert a TradeEvent into a LeaderSignal."""
        from datetime import UTC, datetime

        confidence = min(1.0, max(0.01, profile.roi + 0.5))
        return LeaderSignal(
            leader_wallet=event.wallet,
            leader_name=profile.name,
            leader_rank=profile.rank,
            leader_roi=profile.roi,
            leader_bucket=profile.bucket,
            token_id=event.token_id,
            market_title=event.market_slug,
            side=event.side,
            leader_price_cents=event.price_cents,
            leader_size=event.size,
            current_yes_bid=max(1, event.price_cents - 1),
            current_yes_ask=min(99, event.price_cents + 1),
            leader_confidence=confidence,
            convergence_count=0,
            time_to_resolution_hours=-1.0,
            detected_at=datetime.now(UTC).isoformat(),
        )

    async def handle_ws_trade_event(self, token_id: str) -> list[LeaderSignal]:
        """Handle a WS trade event — confirm which leaders traded.

        Called when we see a trade on a watched market. Checks all
        leaders known to have positions in that market.
        """
        self.ws_events_received += 1
        candidates = self._market_leaders.get(token_id, set())
        if not candidates:
            self.false_positives += 1
            return []

        # Confirm trades for all candidate leaders concurrently
        tasks = []
        for wallet in candidates:
            profile = self._leaders.get(wallet)
            if profile:
                tasks.append(self._confirm_leader_trade(wallet, profile, token_id))

        results = await asyncio.gather(*tasks, return_exceptions=True)

        signals: list[LeaderSignal] = []
        for wallet, result in zip(candidates, results, strict=False):
            if isinstance(result, BaseException):
                continue
            profile = self._leaders.get(wallet)
            if not profile:
                continue
            for event in result:
                self.trades_detected += 1
                signal = self._build_signal_from_event(event, profile)
                signals.append(signal)
                if self.on_signal:
                    self.on_signal(signal)
                if self.on_trade_event:
                    self.on_trade_event(event)

        return signals

    async def connect_and_subscribe(self) -> None:
        """Connect to Polymarket WS and subscribe to watched markets."""
        try:
            import websockets
            import websockets.asyncio.client
        except ImportError:
            logger.warning("websockets not installed, WS detection disabled")
            return

        token_ids = list(self._market_leaders.keys())
        if not token_ids:
            logger.info("No markets to watch, skipping WS connection")
            return

        self._ws = await websockets.asyncio.client.connect(
            WS_BASE_URL,
            ping_interval=10,
            ping_timeout=5,
        )
        self._running = True

        # Subscribe to market channel for trade events
        import json

        await self._ws.send(
            json.dumps(
                {
                    "type": "subscribe",
                    "channel": "market",
                    "assets_id": token_ids[:100],  # WS limit
                }
            )
        )
        logger.info("WS subscribed to %d markets", min(len(token_ids), 100))

    async def run_forever(self) -> None:
        """Process WS messages, triggering trade confirmation on events."""
        import json

        reconnect_count = 0
        while self._running:
            try:
                if self._ws is None:
                    await self.connect_and_subscribe()

                if self._ws is None:
                    break

                async for raw_msg in self._ws:
                    if not self._running:
                        break
                    try:
                        data = json.loads(raw_msg)
                    except (json.JSONDecodeError, TypeError):
                        continue

                    msg_type = data.get("type", data.get("event_type", ""))
                    if msg_type in ("price_change", "last_trade_price", "trade"):
                        token_id = data.get("asset_id", data.get("token_id", ""))
                        if token_id and token_id in self._market_leaders:
                            await self.handle_ws_trade_event(token_id)

            except Exception as e:
                logger.warning("WS error: %s", e)

            if not self._running:
                break

            self._ws = None
            reconnect_count += 1
            if reconnect_count > self.config.max_reconnect_attempts:
                logger.error("Max WS reconnects exceeded")
                break

            await asyncio.sleep(self.config.reconnect_delay_s)

    async def stop(self) -> None:
        """Gracefully stop the detector."""
        self._running = False
        if self._ws:
            await self._ws.close()
            self._ws = None
        if self._client:
            await self._client.aclose()
            self._client = None

    @property
    def stats(self) -> dict:
        return {
            "ws_events_received": self.ws_events_received,
            "trades_detected": self.trades_detected,
            "false_positives": self.false_positives,
            "markets_watched": len(self._market_leaders),
            "leaders_tracked": len(self._leaders),
        }
