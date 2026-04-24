"""Kraken public WS adapter for LOB + trade capture (v2 feed).

Kraken v2 uses ``method=subscribe`` + per-channel params. We subscribe
to ``book`` with depth 10 (or 25/100/500 depending on availability)
and ``trade``.

Reference: https://docs.kraken.com/api/docs/websocket-v2/book/

Wire protocol
-------------
A subscribe response arrives first, then a ``channel=book`` snapshot,
then ``update`` frames. Each ``data`` entry has ``symbol``, ``bids``,
``asks`` as ``[{"price": ..., "qty": ...}, ...]``, and ``timestamp``.
Trade frames use ``channel=trade`` with ``side`` (buy/sell), ``qty``,
``price``, ``trade_id``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sibyl.ingestion.lob_capture import (
    CaptureConfig,
    NormalizedBookEvent,
    NormalizedEvent,
    NormalizedTradeEvent,
)

logger = logging.getLogger(__name__)

KRAKEN_V2_WS = "wss://ws.kraken.com/v2"

_SUPPORTED_DEPTHS = (10, 25, 100, 500, 1000)


def _kraken_depth_for(levels: int) -> int:
    """Snap to a supported Kraken book depth (10 minimum)."""
    for d in _SUPPORTED_DEPTHS:
        if d >= levels:
            return d
    return _SUPPORTED_DEPTHS[-1]


def _iso_to_ns(ts: str) -> int:
    """Parse a Kraken ISO-8601 timestamp to ns.

    Kraken sends strings like ``2025-01-10T04:23:34.123456Z``.
    """
    if not ts:
        return 0
    try:
        # datetime.fromisoformat handles offsets in 3.11+, but Kraken
        # uses "Z" which 3.11 doesn't accept — replace with "+00:00".
        clean = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean)
        return int(dt.timestamp() * 1_000_000_000)
    except ValueError:
        return 0


@dataclass
class KrakenLOBAdapter:
    config: CaptureConfig
    ws_factory: Callable[[str], Awaitable[Any]] | None = None
    _seq: int = field(default=0, init=False)

    def __aiter__(self) -> AsyncIterator[NormalizedEvent]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[NormalizedEvent]:
        ws = await self._connect()
        try:
            await self._subscribe(ws)
            async for raw in ws:
                for evt in self._parse_frame(raw):
                    yield evt
        finally:
            close = getattr(ws, "close", None)
            if close is not None:
                result = close()
                if asyncio.iscoroutine(result):
                    try:
                        await result
                    except Exception:  # noqa: BLE001
                        pass

    async def _connect(self) -> Any:
        if self.ws_factory is not None:
            return await self.ws_factory(KRAKEN_V2_WS)
        import websockets  # noqa: WPS433

        return await websockets.connect(KRAKEN_V2_WS, ping_interval=20, ping_timeout=20)

    async def _subscribe(self, ws: Any) -> None:
        depth = _kraken_depth_for(self.config.depth_levels)
        # Kraken v2 takes an array of symbols per subscribe call.
        await ws.send(
            json.dumps(
                {
                    "method": "subscribe",
                    "params": {
                        "channel": "book",
                        "symbol": list(self.config.symbols),
                        "depth": depth,
                        "snapshot": True,
                    },
                }
            )
        )
        await ws.send(
            json.dumps(
                {
                    "method": "subscribe",
                    "params": {
                        "channel": "trade",
                        "symbol": list(self.config.symbols),
                        "snapshot": False,
                    },
                }
            )
        )

    def _parse_frame(self, raw: str | bytes) -> list[NormalizedEvent]:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(msg, dict):
            return []
        channel = str(msg.get("channel", ""))
        if channel == "book":
            return list(self._parse_book(msg))
        if channel == "trade":
            return list(self._parse_trade(msg))
        return []

    def parse_frame(self, raw: str | bytes) -> list[NormalizedEvent]:
        return self._parse_frame(raw)

    def _parse_book(self, msg: dict[str, Any]) -> list[NormalizedBookEvent]:
        raw_type = str(msg.get("type", "update"))
        update_type: Any = "snapshot" if raw_type == "snapshot" else "delta"
        out: list[NormalizedBookEvent] = []
        for entry in msg.get("data", []) or []:
            if not isinstance(entry, dict):
                continue
            symbol = str(entry.get("symbol", ""))
            ts_ns = _iso_to_ns(str(entry.get("timestamp", "")))
            for side_key, side_label in (("bids", "bid"), ("asks", "ask")):
                for lvl in entry.get(side_key, []) or []:
                    if not isinstance(lvl, dict):
                        continue
                    try:
                        price = float(lvl["price"])
                        size = float(lvl["qty"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    self._seq += 1
                    out.append(
                        NormalizedBookEvent(
                            ts_ns=ts_ns,
                            symbol=symbol,
                            side=side_label,  # type: ignore[arg-type]
                            price=price,
                            size=size,
                            seq=self._seq,
                            update_type=update_type,
                        )
                    )
        return out

    def _parse_trade(self, msg: dict[str, Any]) -> list[NormalizedTradeEvent]:
        out: list[NormalizedTradeEvent] = []
        for entry in msg.get("data", []) or []:
            if not isinstance(entry, dict):
                continue
            try:
                price = float(entry["price"])
                size = float(entry["qty"])
            except (KeyError, TypeError, ValueError):
                continue
            out.append(
                NormalizedTradeEvent(
                    ts_ns=_iso_to_ns(str(entry.get("timestamp", ""))),
                    symbol=str(entry.get("symbol", "")),
                    price=price,
                    size=size,
                    side="buy" if str(entry.get("side", "")).lower() == "buy" else "sell",
                    trade_id=str(entry.get("trade_id", "")),
                )
            )
        return out
