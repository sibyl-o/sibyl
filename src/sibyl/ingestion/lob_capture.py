"""24/7 LOB tick firehose — core orchestration.

``LOBCapturer`` is an async context manager that:

1. Connects to an exchange's public WS feed via a pluggable
   ``exchange_adapter`` (see :mod:`sibyl.ingestion.exchange_adapters`).
2. Consumes normalized book and trade events.
3. Buffers them in memory, flushing to parquet every
   ``flush_interval_s`` seconds.
4. Rotates files at UTC-day boundaries when ``rotate_daily`` is set.

Design notes
------------
- The capturer is intentionally pure-async with no threads. Parquet
  writes happen inline on the event-loop thread but are small (bounded
  buffer, typically <1 MB per flush) and use pyarrow's C++ writer so
  they don't block meaningfully.
- File writes are atomic: each flush writes to a ``.tmp`` file next to
  the target and ``os.replace``s it in. This prevents partially-written
  files if the process is SIGKILL'd mid-flush. When the same daily file
  already exists, the on-disk table is read, concatenated, and rewritten
  atomically. (For steady-state production use the batches are small
  enough that this is fine; if it becomes a bottleneck, swap to a
  ``ParquetWriter`` per-file with an explicit ``close()`` on shutdown.)
- Empty buffers are a no-op on flush. Shutdown always attempts a final
  flush so no events in the in-memory buffer are lost when the service
  stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import pyarrow as pa
import pyarrow.parquet as pq

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Normalized event shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NormalizedBookEvent:
    """A single (side, price, size) level update from a book feed.

    A single WS frame typically yields multiple ``NormalizedBookEvent``
    records — one per level touched. ``seq`` is the exchange sequence
    number when available; otherwise a monotonically increasing counter
    supplied by the adapter.
    """

    ts_ns: int
    symbol: str
    side: Literal["bid", "ask"]
    price: float
    size: float
    seq: int
    update_type: Literal["snapshot", "delta"]


@dataclass(frozen=True)
class NormalizedTradeEvent:
    """A single public trade print."""

    ts_ns: int
    symbol: str
    price: float
    size: float
    side: Literal["buy", "sell"]
    trade_id: str


NormalizedEvent = NormalizedBookEvent | NormalizedTradeEvent


class ExchangeAdapter(Protocol):
    """Adapter protocol — yields normalized events from an exchange WS.

    Adapters are async iterators. They manage their own WS connection,
    reconnection, and snapshot/delta reconciliation. The capturer only
    pumps events out and persists them.
    """

    def __aiter__(self) -> AsyncIterator[NormalizedEvent]: ...


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class CaptureConfig:
    """Configuration for one capture run.

    Attributes
    ----------
    exchange:
        Short key used by the adapter factory (``bybit``, ``kraken``,
        ``alpaca``). Must match an entry in
        :func:`sibyl.ingestion.exchange_adapters.build_adapter`.
    symbols:
        Exchange-native symbol strings (e.g. ``BTCUSDT`` for Bybit,
        ``XBT/USD`` for Kraken, ``BTC/USD`` for Alpaca crypto).
    depth_levels:
        Book depth to subscribe to. Exchanges expose different depth
        tiers; the adapter chooses the nearest supported level.
    output_dir:
        Root directory for parquet files. Files live under
        ``<output_dir>/<symbol>_<YYYY-MM-DD>_book.parquet`` and
        ``..._trades.parquet``.
    rotate_daily:
        If True, file name includes the UTC date and rotates at
        midnight UTC.
    flush_interval_s:
        Seconds between flushes. Smaller = more disk IO, less replay
        lag; larger = bigger loss window on SIGKILL.
    """

    exchange: str
    symbols: list[str]
    output_dir: Path
    depth_levels: int = 5
    rotate_daily: bool = True
    flush_interval_s: float = 30.0

    def __post_init__(self) -> None:
        if not self.symbols:
            raise ValueError("CaptureConfig.symbols must be non-empty")
        if self.depth_levels <= 0:
            raise ValueError("CaptureConfig.depth_levels must be positive")
        if self.flush_interval_s <= 0:
            raise ValueError("CaptureConfig.flush_interval_s must be positive")
        self.output_dir = Path(self.output_dir)


# ---------------------------------------------------------------------------
# Parquet schemas
# ---------------------------------------------------------------------------


def _book_schema() -> pa.Schema:
    return pa.schema(
        [
            pa.field("ts_ns", pa.int64(), nullable=False),
            pa.field("symbol", pa.string(), nullable=False),
            pa.field("side", pa.string(), nullable=False),
            pa.field("price", pa.float64(), nullable=False),
            pa.field("size", pa.float64(), nullable=False),
            pa.field("seq", pa.int64(), nullable=False),
            pa.field("update_type", pa.string(), nullable=False),
        ]
    )


def _trade_schema() -> pa.Schema:
    return pa.schema(
        [
            pa.field("ts_ns", pa.int64(), nullable=False),
            pa.field("symbol", pa.string(), nullable=False),
            pa.field("price", pa.float64(), nullable=False),
            pa.field("size", pa.float64(), nullable=False),
            pa.field("side", pa.string(), nullable=False),
            pa.field("trade_id", pa.string(), nullable=False),
        ]
    )


def _today_utc() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Materialize buffered events to Arrow tables
# ---------------------------------------------------------------------------


def _book_events_to_table(events: list[NormalizedBookEvent]) -> pa.Table:
    """Convert a buffer of ``NormalizedBookEvent`` to an Arrow table."""
    return pa.Table.from_pydict(
        {
            "ts_ns": [e.ts_ns for e in events],
            "symbol": [e.symbol for e in events],
            "side": [e.side for e in events],
            "price": [float(e.price) for e in events],
            "size": [float(e.size) for e in events],
            "seq": [int(e.seq) for e in events],
            "update_type": [e.update_type for e in events],
        },
        schema=_book_schema(),
    )


def _trade_events_to_table(events: list[NormalizedTradeEvent]) -> pa.Table:
    return pa.Table.from_pydict(
        {
            "ts_ns": [e.ts_ns for e in events],
            "symbol": [e.symbol for e in events],
            "price": [float(e.price) for e in events],
            "size": [float(e.size) for e in events],
            "side": [e.side for e in events],
            "trade_id": [e.trade_id for e in events],
        },
        schema=_trade_schema(),
    )


def _atomic_write_table(table: pa.Table, target: Path) -> None:
    """Write a parquet table atomically.

    Strategy: if ``target`` exists, read it and concatenate with the
    new rows; then write the merged table to ``target.tmp`` and
    ``os.replace`` it in. Old readers that had the file open at rename
    time see the old contents; new readers see the merged file.

    For the typical 30-second flush cadence + few-hundred-row buffers
    this is trivially fast. At much higher event rates an incremental
    ``ParquetWriter`` would be better; deferred until profiling calls
    for it.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    merged = table
    if target.exists():
        try:
            existing = pq.read_table(target)
            merged = pa.concat_tables([existing, table], promote_options="default")
        except Exception as exc:  # noqa: BLE001 - defensive: corrupt file should not kill capturer
            logger.warning("Failed to read existing %s: %s", target, exc)
    tmp = target.with_suffix(target.suffix + ".tmp")
    pq.write_table(merged, tmp)
    os.replace(tmp, target)


# ---------------------------------------------------------------------------
# LOBCapturer
# ---------------------------------------------------------------------------


@dataclass
class _Buffers:
    book: dict[str, list[NormalizedBookEvent]] = field(default_factory=dict)
    trade: dict[str, list[NormalizedTradeEvent]] = field(default_factory=dict)


class LOBCapturer:
    """Async context manager that drains an exchange adapter to parquet.

    Typical usage::

        async with LOBCapturer(config, adapter_factory=build_adapter) as cap:
            await cap.run()

    ``adapter_factory`` is a callable ``(config) -> ExchangeAdapter``
    so tests can inject fakes without touching the network.
    """

    def __init__(
        self,
        config: CaptureConfig,
        adapter_factory: Callable[[CaptureConfig], ExchangeAdapter],
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self._adapter_factory = adapter_factory
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._buffers = _Buffers()
        self._adapter: ExchangeAdapter | None = None
        self._consumer_task: asyncio.Task[None] | None = None
        self._flusher_task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    # ------------------------------------------------------------------
    # Context-manager plumbing
    # ------------------------------------------------------------------

    async def __aenter__(self) -> LOBCapturer:
        self.config.output_dir.mkdir(parents=True, exist_ok=True)
        self._adapter = self._adapter_factory(self.config)
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.stop()

    # ------------------------------------------------------------------
    # Public control
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Run the capture loop until ``stop()`` is called or adapter ends."""
        if self._adapter is None:  # pragma: no cover - defensive
            raise RuntimeError("LOBCapturer.run() called outside async with")
        self._stop.clear()
        self._consumer_task = asyncio.create_task(
            self._consume(self._adapter), name="lob-capture-consumer"
        )
        self._flusher_task = asyncio.create_task(self._flush_loop(), name="lob-capture-flusher")
        done, pending = await asyncio.wait(
            {self._consumer_task, self._flusher_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for task in done:
            if task.exception() is not None:
                raise task.exception()  # type: ignore[misc]

    async def stop(self) -> None:
        """Signal shutdown, cancel workers, and flush remaining buffers."""
        self._stop.set()
        for task in (self._consumer_task, self._flusher_task):
            if task is None:
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._consumer_task = None
        self._flusher_task = None
        # Final flush — always, so in-memory events are durable.
        self._flush_all()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _consume(self, adapter: ExchangeAdapter) -> None:
        try:
            async for event in adapter:
                self._enqueue(event)
                if self._stop.is_set():
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("LOB adapter consumer crashed")
            raise

    async def _flush_loop(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.config.flush_interval_s)
                except TimeoutError:
                    pass
                self._flush_all()
        except asyncio.CancelledError:
            raise

    def _enqueue(self, event: NormalizedEvent) -> None:
        if isinstance(event, NormalizedBookEvent):
            self._buffers.book.setdefault(event.symbol, []).append(event)
        elif isinstance(event, NormalizedTradeEvent):
            self._buffers.trade.setdefault(event.symbol, []).append(event)
        else:  # pragma: no cover - defensive, Protocol should prevent this
            logger.warning("Unknown event type: %r", type(event))

    def _flush_all(self) -> None:
        """Flush every per-symbol buffer to its per-day parquet file."""
        date_str = self._clock().strftime("%Y-%m-%d") if self.config.rotate_daily else "all"
        for symbol, buf in list(self._buffers.book.items()):
            if not buf:
                continue
            target = self.config.output_dir / f"{symbol}_{date_str}_book.parquet"
            try:
                _atomic_write_table(_book_events_to_table(buf), target)
                buf.clear()
            except Exception:
                logger.exception("Book flush failed for %s → %s", symbol, target)
        for symbol, trade_buf in list(self._buffers.trade.items()):
            if not trade_buf:
                continue
            target = self.config.output_dir / f"{symbol}_{date_str}_trades.parquet"
            try:
                _atomic_write_table(_trade_events_to_table(trade_buf), target)
                trade_buf.clear()
            except Exception:
                logger.exception("Trade flush failed for %s → %s", symbol, target)
