"""Kraken public REST polling adapter for LOB snapshot + trade capture.

The Bybit REST poller (``bybit_rest_lob.BybitRestLOBAdapter``) cannot
run from US infrastructure — Bybit geo-blocks US IPs at the CDN
(403 on every ``api.bybit.com`` request, verified from gmk AND a
residential US IP on 2026-07-03). This adapter is the venue pivot:
Kraken's public market-data REST endpoints require no auth and are
US-accessible, and Kraken spot is a constituent exchange of the CF
Benchmarks BRTI/ETHUSD_RTI indices that Kalshi crypto contracts settle
on — a *settlement-aligned* book, unlike an offshore perp.

Same contract as the Bybit poller: full snapshots only
(``update_type="snapshot"``), so the downstream "latest book" reader
(``sibyl.domains.crypto.data.lob_store``) groups rows by newest
``ts_ns`` instead of replaying a delta stream. (The existing Kraken
*websocket* adapter in ``kraken_lob.py`` emits snapshot-then-delta and
is NOT compatible with that reader — do not swap it in.)

Endpoints (public, NO auth):

- ``GET /0/public/Depth?pair=XBTUSD&count=50``
  → ``result = {"XXBTZUSD": {"asks": [[price, vol, ts_s], ...], "bids": [...]}}``
- ``GET /0/public/Trades?pair=XBTUSD&since=<ns cursor>``
  → ``result = {"XXBTZUSD": [[price, vol, time_s, side b/s, ordertype, misc, trade_id], ...],
     "last": "<ns cursor>"}``

Two Kraken quirks handled here:

- The response ``result`` is keyed by Kraken's *canonical* pair alias
  (request ``XBTUSD`` → key ``XXBTZUSD``), so parsing takes the first
  non-``last`` result key and emits the *configured* symbol.
- ``Trades`` supports a ``since`` cursor (``result.last``, nanoseconds)
  — the poller keeps a per-symbol cursor for incremental reads. On the
  first poll (no cursor) Kraken returns the most recent ~1000 trades;
  ``_iter`` suppresses these to avoid re-emitting the historical backfill
  on every daemon restart — the cursor is re-seeded silently and trade
  emission begins from the second poll onward. A bounded per-symbol dedup
  layer also guards against Kraken's inclusive-edge re-return of the
  boundary trade across consecutive polls.

Two clock domains:

- Book snapshot ``ts_ns``: wall-clock *receive* time. Kraken's Depth
  response carries only per-level last-update times, not a book-snapshot
  time — the book was authoritatively observed at receive time.
- Trade ``ts_ns``: Kraken *exchange* time (``time_s × 1e9``). The
  downstream ``lob_store`` groups book rows by their own ``ts_ns``
  (receive time) and trade rows by exchange time; treat them as separate
  clock domains when joining.

Kraken's public REST rate limit is ~1 req/s per IP; the default 10 s
cadence (2 symbols × 2 endpoints per cycle = 0.4 req/s) sits well
inside it, and errors back off exponentially (capped) so an outage or
a rate-limit response never hot-loops.

HONESTY (S5b): this adapter exists to *start* accruing a LOB corpus.
There is no historical corpus — features derived from this capture are
NaN for every sample that predates the daemon's first enable and gain
value forward only.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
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

KRAKEN_REST_BASE = "https://api.kraken.com"

# Kraken Depth supports count 1-500.
_MAX_REST_DEPTH = 500

# Maximum fingerprints retained per symbol in the trade dedup cache.
# Bounds memory regardless of how many polls accumulate.
_DEDUP_MAXLEN = 5000


def _result_payload(payload: dict[str, Any], endpoint: str) -> dict[str, Any] | None:
    """Validate a Kraken envelope; return ``result`` or None on error."""
    if not isinstance(payload, dict):
        return None
    errors = payload.get("error") or []
    if errors:
        logger.warning("Kraken %s error: %s", endpoint, errors)
        return None
    result = payload.get("result")
    return result if isinstance(result, dict) else None


def _pair_value(result: dict[str, Any]) -> Any:
    """First non-``last`` value in a Kraken result (the canonical-alias key)."""
    for key, value in result.items():
        if key != "last":
            return value
    return None


@dataclass
class KrakenRestLOBAdapter:
    """Async iterator yielding normalized snapshot/trade events from Kraken REST.

    Parameters
    ----------
    config:
        Capture config. ``symbols`` are Kraken pair names as *requested*
        (e.g. ``XBTUSD``, ``ETHUSD``); emitted events carry these names
        regardless of the canonical alias Kraken keys its responses by.
        ``depth_levels`` is clamped to the REST maximum (500).
    poll_interval_s:
        Seconds between poll cycles (one cycle = Depth + Trades for
        every configured symbol). Default 10 s — 0.4 req/s for two
        symbols, well inside Kraken's ~1 req/s public limit.
    http_get:
        Optional injected transport: ``await http_get(path, params) -> dict``
        returning the parsed JSON body. Tests supply canned payloads;
        production lazily builds an ``httpx.AsyncClient``.
    max_backoff_s:
        Cap for the exponential error backoff.
    """

    config: CaptureConfig
    poll_interval_s: float = 10.0
    http_get: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    max_backoff_s: float = 120.0
    _seq: int = field(default=0, init=False)
    # Per-symbol Trades `since` cursor (result.last, ns string).
    _trade_cursors: dict[str, str] = field(default_factory=dict, init=False)
    # Per-symbol bounded dedup cache: fingerprint → None, insertion-ordered so
    # the oldest entry can be evicted cheaply when the cache is full.
    _trade_dedup: dict[str, OrderedDict[str, None]] = field(default_factory=dict, init=False)

    def __aiter__(self) -> AsyncIterator[NormalizedEvent]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[NormalizedEvent]:
        get = self.http_get
        client: Any = None
        if get is None:
            import httpx  # noqa: WPS433 - lazy import; httpx is a core dep

            client = httpx.AsyncClient(base_url=KRAKEN_REST_BASE, timeout=10.0)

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
                            "/0/public/Depth",
                            {
                                "pair": symbol,
                                "count": min(self.config.depth_levels, _MAX_REST_DEPTH),
                            },
                        )
                        for evt in self.parse_depth_payload(book_payload, symbol):
                            yield evt
                        trade_params: dict[str, Any] = {"pair": symbol}
                        # Capture the cursor BEFORE the Trades call to detect the
                        # first poll (prior_cursor is None on the first poll).
                        prior_cursor = self._trade_cursors.get(symbol)
                        if prior_cursor is not None:
                            trade_params["since"] = prior_cursor
                        trade_payload = await get("/0/public/Trades", trade_params)
                        trade_events = self.parse_trades_payload(trade_payload, symbol)
                        if prior_cursor is not None:
                            # Second+ poll: emit newly-seen trades (dedup applied
                            # inside parse_trades_payload).
                            for trade_evt in trade_events:
                                yield trade_evt
                        # else: first poll — parse_trades_payload seeded the cursor
                        # and pre-populated the dedup cache, but the ~1000-trade
                        # historical backfill is suppressed here. On every daemon
                        # restart the first poll silently re-seeds and resumes from
                        # the latest exchange time. The small gap in coverage during
                        # downtime is acceptable for a forward-accruing corpus;
                        # persisting the cursor to disk across restarts is a
                        # deferred optional follow-up.
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - poll loop must survive outages
                        had_error = True
                        logger.warning("Kraken REST poll failed for %s: %s", symbol, exc)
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
    # Parsing — public so tests can feed canned payloads.
    # ------------------------------------------------------------------

    def parse_depth_payload(
        self,
        payload: dict[str, Any],
        symbol: str,
        *,
        ts_ns: int | None = None,
    ) -> list[NormalizedBookEvent]:
        """Map a Kraken Depth payload to snapshot book events.

        ``ts_ns`` overrides the snapshot timestamp (tests); production
        stamps wall-clock receive time — Kraken sends per-level update
        times, not a book time.
        """
        result = _result_payload(payload, "Depth")
        if result is None:
            return []
        book = _pair_value(result)
        if not isinstance(book, dict):
            return []
        snap_ts_ns = ts_ns if ts_ns is not None else time.time_ns()
        out: list[NormalizedBookEvent] = []
        for side_key, side_label in (("bids", "bid"), ("asks", "ask")):
            for lvl in book.get(side_key, []) or []:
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
                        ts_ns=snap_ts_ns,
                        symbol=symbol,
                        side=side_label,  # type: ignore[arg-type]
                        price=price,
                        size=size,
                        seq=self._seq,
                        update_type="snapshot",
                    )
                )
        return out

    def parse_trades_payload(
        self, payload: dict[str, Any], symbol: str
    ) -> list[NormalizedTradeEvent]:
        """Map a Kraken Trades payload to trade events; advance the cursor.

        Rows are ``[price, volume, time_s, side b/s, ordertype, misc,
        trade_id]``, time-ascending. The ``result.last`` cursor is stored
        per symbol so the next poll reads from the boundary trade forward.

        A bounded per-symbol dedup cache (``_DEDUP_MAXLEN`` entries,
        insertion-ordered) drops any trade whose fingerprint was already
        seen — guarding against Kraken's inclusive-edge re-return of the
        boundary trade across consecutive polls, and against any overlap
        from a cursor-less first poll.

        Trade ``ts_ns`` is Kraken *exchange* time (``time_s × 1e9``);
        book snapshot ``ts_ns`` is wall-clock receive time — treat as
        separate clock domains when joining (see module docstring).

        Note: ``_iter`` suppresses the returned events on the first poll
        (when the cursor was ``None`` before the call). This method always
        returns all non-duplicate events it parses, regardless of whether
        it is the first poll; the suppression is the caller's responsibility.
        """
        result = _result_payload(payload, "Trades")
        if result is None:
            return []
        records = _pair_value(result)
        if not isinstance(records, list):
            return []
        seen = self._trade_dedup.setdefault(symbol, OrderedDict())
        out: list[NormalizedTradeEvent] = []
        for rec in records:
            if not isinstance(rec, (list, tuple)) or len(rec) < 4:
                continue
            try:
                price = float(rec[0])
                size = float(rec[1])
                ts_ns_trade = int(float(rec[2]) * 1e9)
            except (TypeError, ValueError):
                continue
            side = "buy" if str(rec[3]).lower() == "b" else "sell"
            trade_id = str(rec[6]) if len(rec) > 6 and rec[6] is not None else ""
            # Fallback id is DEFENSIVE-ONLY: Kraken's REST Trades rows carry an
            # explicit trade_id (field 7) in practice, so this path fires only on
            # malformed/legacy rows. Include price+size+side so distinct same-ns
            # no-id trades stay distinct; two IDENTICAL prints (same ns, price,
            # size, side — e.g. one sweep filling two equal resting orders in one
            # matching cycle) would still collide and drop one. Accepted: the
            # fallback should never fire on real payloads, and a dropped print
            # is bounded to that pathological case (panel-reviewed 2026-07-09).
            resolved_id = trade_id or f"{symbol}-{ts_ns_trade}-{price}-{size}-{side}"
            # Dedup fingerprint: the resolved id already encodes price+size+side
            # for no-id trades, so it covers the inclusive-edge re-return case too.
            fingerprint = resolved_id
            if fingerprint in seen:
                continue  # already emitted — drop silently
            seen[fingerprint] = None
            if len(seen) > _DEDUP_MAXLEN:
                seen.popitem(last=False)  # evict oldest entry to bound memory
            out.append(
                NormalizedTradeEvent(
                    ts_ns=ts_ns_trade,
                    symbol=symbol,
                    price=price,
                    size=size,
                    side=side,  # type: ignore[arg-type]
                    trade_id=resolved_id,
                )
            )
        last = result.get("last")
        # Accept str, int, or float (Kraken returns string in practice; guard
        # against a float to prevent an infinite re-poll on a cursor that never
        # advances because isinstance(float, (str, int)) is False).
        if isinstance(last, (str, int, float)):
            cursor_str = str(int(last)) if isinstance(last, float) else str(last)
            if cursor_str:
                self._trade_cursors[symbol] = cursor_str
        out.sort(key=lambda e: e.ts_ns)
        return out
