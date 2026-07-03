"""Bybit public REST polling adapter for LOB snapshot + trade capture.

The existing :class:`~sibyl.ingestion.exchange_adapters.bybit_lob.BybitLOBAdapter`
consumes the Bybit v5 public *websocket* (snapshot + delta stream). This
adapter is the deliberately-simpler v1 production path (S5b): it polls the
public v5 *REST* market endpoints at a modest cadence and emits **full
snapshots only** (``update_type="snapshot"``), which makes downstream
"latest book" reconstruction trivial — group rows by the newest ``ts_ns``
per symbol instead of replaying a delta stream.

Endpoints (public, NO auth required on Bybit v5):

- ``GET /v5/market/orderbook?category=linear&symbol=BTCUSDT&limit=50``
  → ``result = {s, b: [[price, size], ...], a: [...], ts (ms), u, seq}``
- ``GET /v5/market/recent-trade?category=linear&symbol=BTCUSDT&limit=1000``
  → ``result.list = [{execId, symbol, price, size, side, time (ms str)}, ...]``

Trades are deduplicated per symbol across polls by ``execId`` (bounded
memory). Errors back off exponentially (capped) so a Bybit outage or a
rate-limit response never hot-loops; the poll cadence itself (default one
orderbook + one trades request per symbol per 5 s) is far inside Bybit's
public rate limits.

HONESTY (S5b): this adapter exists to *start* accruing a LOB corpus.
There is no historical Bybit LOB data anywhere — features derived from
this capture are NaN for every sample that predates the daemon's first
enable and gain value forward only.
"""

from __future__ import annotations

import asyncio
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

BYBIT_REST_BASE = "https://api.bybit.com"

# Bybit v5 REST orderbook supports limit 1-500 for linear.
_MAX_REST_DEPTH = 500
_MAX_TRADE_LIMIT = 1000
# Per-symbol dedup memory for trade execIds (recent-trade returns at most
# _MAX_TRADE_LIMIT records per poll; 4x headroom covers overlap comfortably).
_SEEN_TRADE_IDS_CAP = 4 * _MAX_TRADE_LIMIT


@dataclass
class BybitRestLOBAdapter:
    """Async iterator yielding normalized snapshot/trade events from Bybit REST.

    Parameters
    ----------
    config:
        Capture config. ``depth_levels`` is clamped to the REST maximum.
    poll_interval_s:
        Seconds between poll cycles (one cycle = orderbook + trades for
        every configured symbol).
    http_get:
        Optional injected transport: ``await http_get(path, params) -> dict``
        returning the parsed JSON body. Tests supply canned payloads;
        production lazily builds an ``httpx.AsyncClient``.
    max_backoff_s:
        Cap for the exponential error backoff.
    """

    config: CaptureConfig
    poll_interval_s: float = 5.0
    http_get: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    max_backoff_s: float = 60.0
    _seq: int = field(default=0, init=False)
    # Per-symbol insertion-ordered execId dedup (dict used as ordered set).
    _seen_trade_ids: dict[str, dict[str, None]] = field(default_factory=dict, init=False)

    def __aiter__(self) -> AsyncIterator[NormalizedEvent]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[NormalizedEvent]:
        get = self.http_get
        client: Any = None
        if get is None:
            import httpx  # noqa: WPS433 - lazy import; httpx is a core dep

            client = httpx.AsyncClient(base_url=BYBIT_REST_BASE, timeout=10.0)

            async def _get(path: str, params: dict[str, Any]) -> dict[str, Any]:
                resp = await client.get(path, params=params)
                resp.raise_for_status()
                body = resp.json()
                return body if isinstance(body, dict) else {}

            get = _get
        backoff = self.poll_interval_s
        try:
            while True:
                cycle_start = asyncio.get_running_loop().time()
                had_error = False
                for symbol in self.config.symbols:
                    try:
                        book_payload = await get(
                            "/v5/market/orderbook",
                            {
                                "category": "linear",
                                "symbol": symbol,
                                "limit": min(self.config.depth_levels, _MAX_REST_DEPTH),
                            },
                        )
                        for evt in self.parse_orderbook_payload(book_payload):
                            yield evt
                        trade_payload = await get(
                            "/v5/market/recent-trade",
                            {
                                "category": "linear",
                                "symbol": symbol,
                                "limit": _MAX_TRADE_LIMIT,
                            },
                        )
                        for trade_evt in self.parse_trades_payload(trade_payload):
                            yield trade_evt
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - poll loop must survive outages
                        had_error = True
                        logger.warning("Bybit REST poll failed for %s: %s", symbol, exc)
                if had_error:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, self.max_backoff_s)
                else:
                    backoff = self.poll_interval_s
                    elapsed = asyncio.get_running_loop().time() - cycle_start
                    await asyncio.sleep(max(0.0, self.poll_interval_s - elapsed))
        finally:
            if client is not None:
                try:
                    await client.aclose()
                except Exception:  # noqa: BLE001 - teardown must never raise
                    pass

    # ------------------------------------------------------------------
    # Parsing — public so tests can feed canned v5 payloads.
    # ------------------------------------------------------------------

    def parse_orderbook_payload(self, payload: dict[str, Any]) -> list[NormalizedBookEvent]:
        """Map a Bybit v5 REST orderbook payload to snapshot book events."""
        if not isinstance(payload, dict):
            return []
        ret_code = payload.get("retCode", 0)
        if ret_code not in (0, "0", None):
            logger.warning("Bybit orderbook retCode=%s: %s", ret_code, payload.get("retMsg"))
            return []
        result = payload.get("result") or {}
        if not isinstance(result, dict):
            return []
        symbol = str(result.get("s", ""))
        if not symbol:
            return []
        try:
            ts_ns = int(result.get("ts", 0)) * 1_000_000
        except (TypeError, ValueError):
            return []
        out: list[NormalizedBookEvent] = []
        for side_key, side_label in (("b", "bid"), ("a", "ask")):
            for lvl in result.get(side_key, []) or []:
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
                        update_type="snapshot",
                    )
                )
        return out

    def parse_trades_payload(self, payload: dict[str, Any]) -> list[NormalizedTradeEvent]:
        """Map a Bybit v5 REST recent-trade payload to trade events.

        Deduplicates by ``execId`` per symbol across successive polls so
        overlapping poll windows don't double-write prints.
        """
        if not isinstance(payload, dict):
            return []
        ret_code = payload.get("retCode", 0)
        if ret_code not in (0, "0", None):
            logger.warning("Bybit recent-trade retCode=%s: %s", ret_code, payload.get("retMsg"))
            return []
        result = payload.get("result") or {}
        records = result.get("list", []) if isinstance(result, dict) else []
        out: list[NormalizedTradeEvent] = []
        for rec in records or []:
            if not isinstance(rec, dict):
                continue
            symbol = str(rec.get("symbol", ""))
            trade_id = str(rec.get("execId", ""))
            if not symbol or not trade_id:
                continue
            seen = self._seen_trade_ids.setdefault(symbol, {})
            if trade_id in seen:
                continue
            try:
                ts_ns = int(rec["time"]) * 1_000_000
                price = float(rec["price"])
                size = float(rec["size"])
            except (KeyError, TypeError, ValueError):
                continue
            side = "buy" if str(rec.get("side", "")).lower() == "buy" else "sell"
            seen[trade_id] = None
            while len(seen) > _SEEN_TRADE_IDS_CAP:
                seen.pop(next(iter(seen)))
            out.append(
                NormalizedTradeEvent(
                    ts_ns=ts_ns,
                    symbol=symbol,
                    price=price,
                    size=size,
                    side=side,  # type: ignore[arg-type]
                    trade_id=trade_id,
                )
            )
        # recent-trade returns newest-first; emit oldest-first so parquet
        # rows are time-ordered within a poll.
        out.sort(key=lambda e: e.ts_ns)
        return out
