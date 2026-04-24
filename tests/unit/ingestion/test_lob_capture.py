"""Unit tests for the LOB capturer and parquet writer."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from sibyl.ingestion.lob_capture import (
    CaptureConfig,
    LOBCapturer,
    NormalizedBookEvent,
    NormalizedEvent,
    NormalizedTradeEvent,
    _atomic_write_table,
    _book_events_to_table,
    _trade_events_to_table,
)

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeAdapter:
    """Async iterator that replays a pre-supplied list of events."""

    def __init__(self, events: list[NormalizedEvent], stall: float = 0.0) -> None:
        self._events = list(events)
        self._stall = stall

    def __aiter__(self) -> AsyncIterator[NormalizedEvent]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[NormalizedEvent]:
        for e in self._events:
            if self._stall:
                await asyncio.sleep(self._stall)
            yield e
        # Keep the iterator "open" for a beat so the flusher can run.
        await asyncio.sleep(0.01)


def _mk_config(tmp_path: Path, **overrides) -> CaptureConfig:
    kwargs: dict = dict(
        exchange="bybit",
        symbols=["BTCUSDT"],
        output_dir=tmp_path,
        depth_levels=5,
        rotate_daily=True,
        flush_interval_s=0.05,
    )
    kwargs.update(overrides)
    return CaptureConfig(**kwargs)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_capture_config_roundtrip(tmp_path: Path) -> None:
    cfg = CaptureConfig(
        exchange="bybit",
        symbols=["BTCUSDT", "ETHUSDT"],
        output_dir=tmp_path,
        depth_levels=10,
        rotate_daily=False,
        flush_interval_s=5.0,
    )
    assert cfg.exchange == "bybit"
    assert cfg.symbols == ["BTCUSDT", "ETHUSDT"]
    assert cfg.depth_levels == 10
    assert cfg.rotate_daily is False
    assert cfg.flush_interval_s == 5.0
    assert cfg.output_dir == tmp_path


def test_capture_config_rejects_empty_symbols(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="symbols"):
        CaptureConfig(exchange="bybit", symbols=[], output_dir=tmp_path)


def test_capture_config_rejects_nonpositive_depth(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="depth"):
        CaptureConfig(exchange="bybit", symbols=["X"], output_dir=tmp_path, depth_levels=0)


def test_capture_config_rejects_nonpositive_flush(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="flush"):
        CaptureConfig(exchange="bybit", symbols=["X"], output_dir=tmp_path, flush_interval_s=0)


# ---------------------------------------------------------------------------
# Parquet serialization
# ---------------------------------------------------------------------------


def test_parquet_writer_produces_expected_columns(tmp_path: Path) -> None:
    events = [
        NormalizedBookEvent(
            ts_ns=1_700_000_000_000_000_000,
            symbol="BTCUSDT",
            side="bid",
            price=50_000.0,
            size=1.5,
            seq=1,
            update_type="snapshot",
        ),
        NormalizedBookEvent(
            ts_ns=1_700_000_000_100_000_000,
            symbol="BTCUSDT",
            side="ask",
            price=50_001.0,
            size=0.5,
            seq=2,
            update_type="delta",
        ),
    ]
    target = tmp_path / "BTCUSDT_2025-01-01_book.parquet"
    _atomic_write_table(_book_events_to_table(events), target)
    assert target.exists()
    table = pq.read_table(target)
    assert table.num_rows == 2
    assert set(table.column_names) == {
        "ts_ns",
        "symbol",
        "side",
        "price",
        "size",
        "seq",
        "update_type",
    }
    cols = table.to_pydict()
    assert cols["side"] == ["bid", "ask"]
    assert cols["update_type"] == ["snapshot", "delta"]
    assert cols["price"] == [50_000.0, 50_001.0]


def test_parquet_writer_appends_on_second_flush(tmp_path: Path) -> None:
    ev1 = NormalizedTradeEvent(ts_ns=1, symbol="BTC", price=1.0, size=1.0, side="buy", trade_id="a")
    ev2 = NormalizedTradeEvent(
        ts_ns=2, symbol="BTC", price=2.0, size=2.0, side="sell", trade_id="b"
    )
    target = tmp_path / "BTC_2025-01-01_trades.parquet"
    _atomic_write_table(_trade_events_to_table([ev1]), target)
    _atomic_write_table(_trade_events_to_table([ev2]), target)
    table = pq.read_table(target)
    assert table.num_rows == 2
    assert table.to_pydict()["trade_id"] == ["a", "b"]


# ---------------------------------------------------------------------------
# Capturer E2E with fake adapter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capturer_writes_buffered_events_to_parquet(tmp_path: Path) -> None:
    events: list[NormalizedEvent] = [
        NormalizedBookEvent(
            ts_ns=1_700_000_000_000_000_000,
            symbol="BTCUSDT",
            side="bid",
            price=50_000.0,
            size=1.0,
            seq=1,
            update_type="snapshot",
        ),
        NormalizedTradeEvent(
            ts_ns=1_700_000_000_000_000_001,
            symbol="BTCUSDT",
            price=50_000.5,
            size=0.1,
            side="buy",
            trade_id="t1",
        ),
    ]
    cfg = _mk_config(tmp_path)
    async with LOBCapturer(cfg, adapter_factory=lambda _c: _FakeAdapter(events)) as cap:
        await asyncio.wait_for(cap.run(), timeout=2.0)

    book_files = list(tmp_path.glob("*_book.parquet"))
    trade_files = list(tmp_path.glob("*_trades.parquet"))
    assert len(book_files) == 1
    assert len(trade_files) == 1
    assert pq.read_table(book_files[0]).num_rows == 1
    assert pq.read_table(trade_files[0]).num_rows == 1


@pytest.mark.asyncio
async def test_capturer_rotates_at_day_boundary(tmp_path: Path) -> None:
    events = [
        NormalizedBookEvent(
            ts_ns=i,
            symbol="BTCUSDT",
            side="bid",
            price=1.0,
            size=1.0,
            seq=i,
            update_type="delta",
        )
        for i in range(1, 3)
    ]
    cfg = _mk_config(tmp_path)

    # Feed day 1, flush, then feed day 2.
    day = {"value": datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)}

    class _TwoDayAdapter:
        def __init__(self, parent_path: Path) -> None:
            self._first = events[:1]
            self._second = events[1:]
            self._path = parent_path

        def __aiter__(self):
            return self._iter()

        async def _iter(self):
            for e in self._first:
                yield e
            # Wait deterministically until day-1 has been flushed to disk,
            # then switch the clock and emit day-2 events.
            deadline = asyncio.get_running_loop().time() + 3.0
            while asyncio.get_running_loop().time() < deadline:
                if any(self._path.glob("BTCUSDT_2025-01-01_*.parquet")):
                    break
                await asyncio.sleep(0.02)
            day["value"] = datetime(2025, 1, 2, 0, 30, 0, tzinfo=UTC)
            for e in self._second:
                yield e
            # Let the flusher run once more on the new day.
            deadline2 = asyncio.get_running_loop().time() + 3.0
            while asyncio.get_running_loop().time() < deadline2:
                if any(self._path.glob("BTCUSDT_2025-01-02_*.parquet")):
                    break
                await asyncio.sleep(0.02)

    cap = LOBCapturer(
        cfg,
        adapter_factory=lambda _c: _TwoDayAdapter(tmp_path),
        clock=lambda: day["value"],
    )
    async with cap:
        await asyncio.wait_for(cap.run(), timeout=10.0)

    book_files = sorted(p.name for p in tmp_path.glob("*_book.parquet"))
    assert book_files == [
        "BTCUSDT_2025-01-01_book.parquet",
        "BTCUSDT_2025-01-02_book.parquet",
    ]


@pytest.mark.asyncio
async def test_capturer_flushes_on_timer_with_partial_buffer(tmp_path: Path) -> None:
    """A long-lived adapter should see periodic flushes, not just one at end."""

    written_between_events: dict[str, int] = {"count": 0}
    first_flush_done = asyncio.Event()

    class _SlowAdapter:
        def __aiter__(self):
            return self._iter()

        async def _iter(self):
            yield NormalizedBookEvent(
                ts_ns=1,
                symbol="BTCUSDT",
                side="bid",
                price=1.0,
                size=1.0,
                seq=1,
                update_type="delta",
            )
            # Wait until the timer-driven flusher has actually produced a
            # file on disk, then probe it. This is deterministic — no
            # wall-clock sleep race.
            deadline = asyncio.get_running_loop().time() + 2.0
            while asyncio.get_running_loop().time() < deadline:
                parquet_files = list(tmp_path.glob("*_book.parquet"))
                if parquet_files:
                    written_between_events["count"] = pq.read_table(
                        parquet_files[0]
                    ).num_rows
                    first_flush_done.set()
                    break
                await asyncio.sleep(0.02)
            yield NormalizedBookEvent(
                ts_ns=2,
                symbol="BTCUSDT",
                side="ask",
                price=1.0,
                size=1.0,
                seq=2,
                update_type="delta",
            )

    cfg = _mk_config(tmp_path)
    async with LOBCapturer(cfg, adapter_factory=lambda _c: _SlowAdapter()) as cap:
        await asyncio.wait_for(cap.run(), timeout=5.0)

    assert first_flush_done.is_set(), "Flusher never ran — likely scheduling issue."
    assert written_between_events["count"] == 1  # first event flushed mid-stream
    files = list(tmp_path.glob("*_book.parquet"))
    assert len(files) == 1
    assert pq.read_table(files[0]).num_rows == 2  # final flush appended event 2


@pytest.mark.asyncio
async def test_capturer_drains_buffer_on_cancel(tmp_path: Path) -> None:
    """Cancelling mid-stream must still flush in-memory events."""

    class _InfiniteAdapter:
        def __aiter__(self):
            return self._iter()

        async def _iter(self):
            seq = 0
            while True:
                seq += 1
                yield NormalizedBookEvent(
                    ts_ns=seq,
                    symbol="BTCUSDT",
                    side="bid",
                    price=1.0,
                    size=1.0,
                    seq=seq,
                    update_type="delta",
                )
                await asyncio.sleep(0.001)

    cfg = _mk_config(tmp_path, flush_interval_s=60.0)  # no auto-flush during test
    cap = LOBCapturer(cfg, adapter_factory=lambda _c: _InfiniteAdapter())
    async with cap:
        run_task = asyncio.create_task(cap.run())
        await asyncio.sleep(0.2)
        await cap.stop()
        # run() must return cleanly after stop().
        try:
            await asyncio.wait_for(run_task, timeout=1.0)
        except asyncio.CancelledError:
            pass

    files = list(tmp_path.glob("*_book.parquet"))
    assert len(files) == 1, "Cancelled capturer must flush remaining buffer."
    assert pq.read_table(files[0]).num_rows > 0
