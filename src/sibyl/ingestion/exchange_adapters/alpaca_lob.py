"""Alpaca public WS adapter for quote + trade capture.

Alpaca does NOT expose true L2 order-book depth on its retail feed —
only top-of-book quotes (bid/ask) plus trade prints. For this capture
layer, each ``quote`` frame is emitted as two ``NormalizedBookEvent``
records (one bid, one ask at depth=1, ``update_type="delta"``). This
is enough for the queue-position model and LOB replay to operate in
top-of-book mode; deeper microstructure models should use the crypto
or equity adapters that support real L2 (Bybit, Kraken).

Endpoint choice
---------------
The adapter picks the stream URL based on ``config.exchange_flavor``
(passed via env var ``ALPACA_STREAM_URL`` if set), defaulting to the
IEX equity feed. Crypto symbols route to the crypto stream. Auth is
performed at connection time using ``APCA_API_KEY_ID`` /
``APCA_API_SECRET_KEY`` from the environment.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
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

ALPACA_CRYPTO_WS = "wss://stream.data.alpaca.markets/v1beta3/crypto/us"
ALPACA_IEX_WS = "wss://stream.data.alpaca.markets/v2/iex"


def _looks_like_crypto(sym: str) -> bool:
    return "/" in sym  # Alpaca crypto symbols are like "BTC/USD"


def _choose_url(symbols: list[str]) -> str:
    env = os.environ.get("ALPACA_STREAM_URL")
    if env:
        return env
    if any(_looks_like_crypto(s) for s in symbols):
        return ALPACA_CRYPTO_WS
    return ALPACA_IEX_WS


def _iso_to_ns(ts: str) -> int:
    if not ts:
        return 0
    try:
        clean = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean)
        return int(dt.timestamp() * 1_000_000_000)
    except ValueError:
        return 0


@dataclass
class AlpacaLOBAdapter:
    config: CaptureConfig
    ws_factory: Callable[[str], Awaitable[Any]] | None = None
    _seq: int = field(default=0, init=False)
    _trade_counter: int = field(default=0, init=False)

    def __aiter__(self) -> AsyncIterator[NormalizedEvent]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[NormalizedEvent]:
        url = _choose_url(self.config.symbols)
        ws = await self._connect(url)
        try:
            await self._auth(ws)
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

    async def _connect(self, url: str) -> Any:
        if self.ws_factory is not None:
            return await self.ws_factory(url)
        import websockets  # noqa: WPS433

        return await websockets.connect(url, ping_interval=20, ping_timeout=20)

    async def _auth(self, ws: Any) -> None:
        key = os.environ.get("APCA_API_KEY_ID")
        secret = os.environ.get("APCA_API_SECRET_KEY")
        if not key or not secret:
            logger.warning(
                "Alpaca WS: APCA_API_KEY_ID / APCA_API_SECRET_KEY not set — "
                "auth will fail on public-data feeds."
            )
            return
        await ws.send(json.dumps({"action": "auth", "key": key, "secret": secret}))

    async def _subscribe(self, ws: Any) -> None:
        await ws.send(
            json.dumps(
                {
                    "action": "subscribe",
                    "trades": list(self.config.symbols),
                    "quotes": list(self.config.symbols),
                }
            )
        )

    def _parse_frame(self, raw: str | bytes) -> list[NormalizedEvent]:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return []
        # Alpaca batches events into JSON arrays.
        if isinstance(msg, dict):
            msg = [msg]
        if not isinstance(msg, list):
            return []
        out: list[NormalizedEvent] = []
        for entry in msg:
            if not isinstance(entry, dict):
                continue
            typ = str(entry.get("T", ""))
            if typ == "q":
                out.extend(self._parse_quote(entry))
            elif typ == "t":
                trade = self._parse_trade(entry)
                if trade is not None:
                    out.append(trade)
        return out

    def parse_frame(self, raw: str | bytes) -> list[NormalizedEvent]:
        return self._parse_frame(raw)

    def _parse_quote(self, entry: dict[str, Any]) -> list[NormalizedBookEvent]:
        try:
            bid_px = float(entry.get("bp", 0.0) or 0.0)
            bid_sz = float(entry.get("bs", 0.0) or 0.0)
            ask_px = float(entry.get("ap", 0.0) or 0.0)
            ask_sz = float(entry.get("as", 0.0) or 0.0)
        except (TypeError, ValueError):
            return []
        symbol = str(entry.get("S", ""))
        ts_ns = _iso_to_ns(str(entry.get("t", "")))
        self._seq += 1
        bid_seq = self._seq
        self._seq += 1
        ask_seq = self._seq
        return [
            NormalizedBookEvent(
                ts_ns=ts_ns,
                symbol=symbol,
                side="bid",
                price=bid_px,
                size=bid_sz,
                seq=bid_seq,
                update_type="delta",
            ),
            NormalizedBookEvent(
                ts_ns=ts_ns,
                symbol=symbol,
                side="ask",
                price=ask_px,
                size=ask_sz,
                seq=ask_seq,
                update_type="delta",
            ),
        ]

    def _parse_trade(self, entry: dict[str, Any]) -> NormalizedTradeEvent | None:
        try:
            price = float(entry["p"])
            size = float(entry["s"])
        except (KeyError, TypeError, ValueError):
            return None
        self._trade_counter += 1
        # Alpaca trade IDs come as "i"; if missing, synthesize one so
        # replay doesn't collapse distinct prints at the same price/ts.
        trade_id = str(entry.get("i", f"alpaca-{self._trade_counter}"))
        # Alpaca IEX trades don't carry an aggressor side; default to
        # "buy" so downstream ``Lee-Ready`` classifier can relabel.
        side_raw = str(entry.get("tks", "") or entry.get("side", "")).lower()
        side = "sell" if side_raw in {"sell", "s", "sold"} else "buy"
        return NormalizedTradeEvent(
            ts_ns=_iso_to_ns(str(entry.get("t", ""))),
            symbol=str(entry.get("S", "")),
            price=price,
            size=size,
            side=side,  # type: ignore[arg-type]
            trade_id=trade_id,
        )
