"""Bybit public WS adapter for LOB + trade capture.

Subscribes to ``orderbook.<depth>.<symbol>`` and
``publicTrade.<symbol>`` on Bybit v5 (linear perps). The public feed
requires no auth.

Reference: https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook

Wire protocol
-------------
The feed sends JSON with ``topic``, ``type`` (``snapshot`` | ``delta``),
``ts`` (ms), and ``data`` containing ``b`` (bids) and ``a`` (asks) as
``[[price_str, size_str], ...]``. For ``publicTrade``, ``data`` is a
list of records with ``T`` (ts ms), ``p`` (price), ``v`` (size), ``S``
(``Buy``/``Sell``), and ``i`` (trade id).

This adapter normalizes all of that into the shared event dataclasses
the capturer persists. Size ``0`` in a delta frame means "remove that
level"; we preserve it verbatim (size=0 rows) so the replay engine can
reconstruct the book.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sibyl.ingestion.lob_capture import (
    CaptureConfig,
    NormalizedBookEvent,
    NormalizedEvent,
    NormalizedTradeEvent,
)

logger = logging.getLogger(__name__)

BYBIT_LINEAR_WS = "wss://stream.bybit.com/v5/public/linear"

# Bybit v5 supports depths 1, 50, 200, 500 for linear. 50 is the best
# match for the project's default depth=5 (we just consume the top 5
# once the frames arrive; 50 covers anything up to depth=50).
_SUPPORTED_DEPTHS = (1, 50, 200, 500)


def _bybit_depth_for(levels: int) -> int:
    """Snap a requested depth to the nearest supported Bybit tier."""
    if levels > _SUPPORTED_DEPTHS[-1]:
        return _SUPPORTED_DEPTHS[-1]
    return min(d for d in _SUPPORTED_DEPTHS if d >= levels)


@dataclass
class BybitLOBAdapter:
    """Async iterator yielding normalized events from Bybit.

    Parameters
    ----------
    config:
        Capture config. ``depth_levels`` is snapped to a Bybit tier.
    ws_factory:
        Optional async callable returning an object with ``send`` and
        ``__aiter__`` (``websockets.connect``-compatible). Tests supply
        a fake; production code defers the import of ``websockets``
        until this is first used.
    """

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
                    with _suppress():
                        await result

    async def _connect(self) -> Any:
        if self.ws_factory is not None:
            return await self.ws_factory(BYBIT_LINEAR_WS)
        import websockets  # noqa: WPS433 - lazy import; websockets is in core deps

        return await websockets.connect(BYBIT_LINEAR_WS, ping_interval=20, ping_timeout=20)

    async def _subscribe(self, ws: Any) -> None:
        depth = _bybit_depth_for(self.config.depth_levels)
        args: list[str] = []
        for sym in self.config.symbols:
            args.append(f"orderbook.{depth}.{sym}")
            args.append(f"publicTrade.{sym}")
        await ws.send(json.dumps({"op": "subscribe", "args": args}))

    # ------------------------------------------------------------------
    # Parsing — public so tests can call it with canned frames.
    # ------------------------------------------------------------------

    def _parse_frame(self, raw: str | bytes) -> list[NormalizedEvent]:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Non-JSON Bybit frame dropped")
            return []
        if not isinstance(msg, dict) or "topic" not in msg:
            return []
        topic = str(msg.get("topic", ""))
        if topic.startswith("orderbook."):
            return list(self._parse_orderbook(msg))
        if topic.startswith("publicTrade."):
            return list(self._parse_trade(msg))
        return []

    def parse_frame(self, raw: str | bytes) -> list[NormalizedEvent]:
        """Public wrapper for tests."""
        return self._parse_frame(raw)

    def _parse_orderbook(self, msg: dict[str, Any]) -> list[NormalizedBookEvent]:
        data = msg.get("data", {}) or {}
        symbol = str(data.get("s", ""))
        raw_type = str(msg.get("type", "delta"))
        update_type: Any = "snapshot" if raw_type == "snapshot" else "delta"
        ts_ms = int(msg.get("ts", 0))
        ts_ns = ts_ms * 1_000_000
        out: list[NormalizedBookEvent] = []
        for side_key, side_label in (("b", "bid"), ("a", "ask")):
            for lvl in data.get(side_key, []) or []:
                if not isinstance(lvl, (list, tuple)) or len(lvl) < 2:
                    continue
                try:
                    price = float(lvl[0])
                    size = float(lvl[1])
                except (TypeError, ValueError):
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
        for rec in msg.get("data", []) or []:
            if not isinstance(rec, dict):
                continue
            try:
                ts_ns = int(rec["T"]) * 1_000_000
                price = float(rec["p"])
                size = float(rec["v"])
            except (KeyError, TypeError, ValueError):
                continue
            side = "buy" if str(rec.get("S", "")).lower() == "buy" else "sell"
            out.append(
                NormalizedTradeEvent(
                    ts_ns=ts_ns,
                    symbol=str(rec.get("s", "")),
                    price=price,
                    size=size,
                    side=side,  # type: ignore[arg-type]
                    trade_id=str(rec.get("i", "")),
                )
            )
        return out


class _suppress:
    """Tiny ``contextlib.suppress``-alike that ignores everything.

    Used when closing a WS we don't own — we never want adapter
    teardown to raise.
    """

    def __enter__(self) -> None:
        return None

    def __exit__(self, *_: Any) -> bool:
        return True
