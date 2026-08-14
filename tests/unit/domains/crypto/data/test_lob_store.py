"""Unit tests for the CEX LOB capture read-side (S5b).

Synthetic parquet only — no network, no live capture daemon.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sibyl.domains.crypto.data.lob_store import (
    load_lob_context,
    read_book_at,
    read_latest_book,
    read_recent_trades,
)
from sibyl.markets.base import OrderBook

NOW = datetime(2026, 7, 3, 12, 0, 0, tzinfo=UTC)


def _ns(dt: datetime) -> int:
    return int(dt.timestamp() * 1e9)


def _write_book(
    capture_dir: Path,
    symbol: str,
    ts: datetime,
    *,
    update_type: str = "snapshot",
    date: str | None = None,
) -> None:
    """Write one 2-bid/2-ask book snapshot in the capturer's schema."""
    ts_ns = _ns(ts)
    rows = {
        "ts_ns": [ts_ns] * 4,
        "symbol": [symbol] * 4,
        "side": ["bid", "bid", "ask", "ask"],
        "price": [65432.10, 65431.90, 65432.30, 65432.50],
        "size": [1.5, 2.0, 0.75, 3.25],
        "seq": [1, 2, 3, 4],
        "update_type": [update_type] * 4,
    }
    date = date or ts.strftime("%Y-%m-%d")
    capture_dir.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(rows), capture_dir / f"{symbol}_{date}_book.parquet")


def _write_trades(capture_dir: Path, symbol: str, ts: datetime, n: int = 60) -> None:
    """Write n alternating buy/sell prints ending at ts (1s apart)."""
    times = [ts - timedelta(seconds=n - i) for i in range(n)]
    rows = {
        "ts_ns": [_ns(t) for t in times],
        "symbol": [symbol] * n,
        "price": [65000.0 + i for i in range(n)],
        "size": [1.0] * n,  # ~65k USD per print → many dollar bars at 1M
        "side": ["buy" if i % 3 else "sell" for i in range(n)],
        "trade_id": [f"t{i}" for i in range(n)],
    }
    capture_dir.mkdir(parents=True, exist_ok=True)
    date = ts.strftime("%Y-%m-%d")
    pq.write_table(pa.table(rows), capture_dir / f"{symbol}_{date}_trades.parquet")


class TestReadLatestBook:
    def test_fresh_snapshot_roundtrips_to_orderbook(self, tmp_path: Path) -> None:
        _write_book(tmp_path, "XBTUSD", NOW - timedelta(seconds=10))
        book = read_latest_book(tmp_path, "XBTUSD", now=NOW)

        assert isinstance(book, OrderBook)
        assert book.contract_id == "CEX-LOB-XBTUSD"
        # Prices → integer cents; bids desc, asks asc
        assert [lv.price_cents for lv in book.yes_bids] == [6543210, 6543190]
        assert [lv.price_cents for lv in book.yes_asks] == [6543230, 6543250]
        # Sizes → micro-coin integers
        assert book.yes_bids[0].quantity == 1_500_000
        assert book.yes_asks[1].quantity == 3_250_000
        assert book.best_bid_cents == 6543210
        assert book.spread_cents == 20

    def test_stale_snapshot_returns_none(self, tmp_path: Path) -> None:
        _write_book(tmp_path, "XBTUSD", NOW - timedelta(seconds=300))
        assert read_latest_book(tmp_path, "XBTUSD", now=NOW, max_age_s=120.0) is None

    def test_missing_dir_returns_none(self, tmp_path: Path) -> None:
        assert read_latest_book(tmp_path / "nope", "XBTUSD", now=NOW) is None

    def test_delta_rows_are_ignored(self, tmp_path: Path) -> None:
        _write_book(tmp_path, "XBTUSD", NOW - timedelta(seconds=5), update_type="delta")
        assert read_latest_book(tmp_path, "XBTUSD", now=NOW) is None

    def test_reads_yesterday_file_near_midnight(self, tmp_path: Path) -> None:
        just_after_midnight = datetime(2026, 7, 3, 0, 0, 30, tzinfo=UTC)
        snap_ts = just_after_midnight - timedelta(seconds=60)  # 2026-07-02 file
        _write_book(tmp_path, "XBTUSD", snap_ts)
        book = read_latest_book(tmp_path, "XBTUSD", now=just_after_midnight)
        assert book is not None

    def test_zero_size_levels_dropped(self, tmp_path: Path) -> None:
        ts = NOW - timedelta(seconds=5)
        rows = {
            "ts_ns": [_ns(ts)] * 2,
            "symbol": ["XBTUSD"] * 2,
            "side": ["bid", "ask"],
            "price": [65432.10, 65432.30],
            "size": [0.0, 1.0],
            "seq": [1, 2],
            "update_type": ["snapshot"] * 2,
        }
        tmp_path.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table(rows), tmp_path / f"XBTUSD_{ts.strftime('%Y-%m-%d')}_book.parquet")
        book = read_latest_book(tmp_path, "XBTUSD", now=NOW)
        assert book is not None
        assert book.yes_bids == []
        assert len(book.yes_asks) == 1


class TestReadRecentTrades:
    def test_reads_window_time_ascending(self, tmp_path: Path) -> None:
        _write_trades(tmp_path, "XBTUSD", NOW - timedelta(seconds=5), n=30)
        trades = read_recent_trades(tmp_path, "XBTUSD", now=NOW, lookback_s=3600)
        assert len(trades) == 30
        assert trades == sorted(trades, key=lambda t: t.timestamp)
        assert {t.direction for t in trades} == {"buy", "sell"}

    def test_lookback_excludes_old_prints(self, tmp_path: Path) -> None:
        _write_trades(tmp_path, "XBTUSD", NOW - timedelta(hours=10), n=30)
        assert read_recent_trades(tmp_path, "XBTUSD", now=NOW, lookback_s=3600) == []

    def test_missing_file_returns_empty(self, tmp_path: Path) -> None:
        assert read_recent_trades(tmp_path, "XBTUSD", now=NOW) == []


class TestLoadLobContext:
    def test_fresh_capture_yields_both_slices(self, tmp_path: Path) -> None:
        _write_book(tmp_path, "XBTUSD", NOW - timedelta(seconds=10))
        _write_trades(tmp_path, "XBTUSD", NOW - timedelta(seconds=5), n=60)

        ctx = load_lob_context("BTC", as_of=NOW, capture_dir=tmp_path)

        assert "lob_books" in ctx
        assert isinstance(ctx["lob_books"]["BTC"], OrderBook)
        # 60 prints × ~65k USD ≈ 3.9M notional → several 1M dollar bars
        assert "dollar_bar_data" in ctx
        dbd = ctx["dollar_bar_data"]
        assert math.isfinite(dbd["dollar_bar_buy_imbalance"])
        assert 0.0 <= dbd["dollar_bar_buy_imbalance"] <= 1.0

    def test_stale_book_omits_lob_books(self, tmp_path: Path) -> None:
        _write_book(tmp_path, "XBTUSD", NOW - timedelta(seconds=600))
        ctx = load_lob_context("BTC", as_of=NOW, capture_dir=tmp_path)
        assert "lob_books" not in ctx

    def test_no_capture_dir_yields_empty(self, tmp_path: Path) -> None:
        ctx = load_lob_context("BTC", as_of=NOW, capture_dir=tmp_path / "nope")
        assert ctx == {}

    def test_unknown_asset_yields_empty(self, tmp_path: Path) -> None:
        _write_book(tmp_path, "XBTUSD", NOW - timedelta(seconds=10))
        assert load_lob_context("DOGE", as_of=NOW, capture_dir=tmp_path) == {}

    def test_few_trades_omit_dollar_bar_data(self, tmp_path: Path) -> None:
        # 3 prints ≈ 195k USD < the 1M BTC threshold → no completed bars
        _write_trades(tmp_path, "XBTUSD", NOW - timedelta(seconds=5), n=3)
        ctx = load_lob_context("BTC", as_of=NOW, capture_dir=tmp_path)
        assert "dollar_bar_data" not in ctx


class TestCaptureToContextRoundtrip:
    @pytest.mark.asyncio
    async def test_capturer_output_is_readable_by_lob_store(self, tmp_path: Path) -> None:
        """Full loop: normalized events → LOBCapturer parquet → read_latest_book."""
        import asyncio
        from collections.abc import AsyncIterator

        from sibyl.ingestion.lob_capture import (
            CaptureConfig,
            LOBCapturer,
            NormalizedBookEvent,
            NormalizedEvent,
        )

        snap_ts = NOW - timedelta(seconds=10)
        events: list[NormalizedEvent] = [
            NormalizedBookEvent(
                ts_ns=_ns(snap_ts),
                symbol="ETHUSD",
                side=side,  # type: ignore[arg-type]
                price=price,
                size=size,
                seq=i,
                update_type="snapshot",
            )
            for i, (side, price, size) in enumerate(
                [("bid", 3500.10, 10.0), ("bid", 3500.00, 12.0), ("ask", 3500.30, 8.0)]
            )
        ]

        class _FakeAdapter:
            def __aiter__(self) -> AsyncIterator[NormalizedEvent]:
                return self._iter()

            async def _iter(self) -> AsyncIterator[NormalizedEvent]:
                for e in events:
                    yield e
                await asyncio.sleep(0.01)

        # Clock pinned to NOW so the per-day file matches _candidate_files.
        cfg = CaptureConfig(
            exchange="kraken-rest",
            symbols=["ETHUSD"],
            output_dir=tmp_path,
            flush_interval_s=0.05,
        )
        cap = LOBCapturer(cfg, adapter_factory=lambda _c: _FakeAdapter(), clock=lambda: NOW)
        async with cap:
            await asyncio.wait_for(cap.run(), timeout=2.0)

        book = read_latest_book(tmp_path, "ETHUSD", now=NOW)
        assert book is not None
        assert [lv.price_cents for lv in book.yes_bids] == [350010, 350000]
        assert [lv.price_cents for lv in book.yes_asks] == [350030]
        assert book.yes_bids[0].quantity == 10_000_000


class TestReadBookAt:
    """Windowed contemporaneous read (basis amendment #1805).

    ``read_latest_book`` applies only a LOWER cutoff (newest snapshot with
    ts >= now - max_age) — with ``now`` set to a historical reference
    timestamp it happily returns a book from HOURS after it, silently
    degrading a "book at print time" read into "the live book". The gate
    measurement needs both sides bounded and the snapshot nearest ``at``.
    """

    @staticmethod
    def _write_snapshots(
        capture_dir: Path, symbol: str, stamps: list[tuple[datetime, float]]
    ) -> None:
        """One 1-bid/1-ask snapshot per (ts, mid) — mid encodes identity."""
        rows: dict[str, list] = {
            "ts_ns": [],
            "symbol": [],
            "side": [],
            "price": [],
            "size": [],
            "seq": [],
            "update_type": [],
        }
        seq = 0
        for ts, mid in stamps:
            for side, price in (("bid", mid - 5.0), ("ask", mid + 5.0)):
                seq += 1
                rows["ts_ns"].append(_ns(ts))
                rows["symbol"].append(symbol)
                rows["side"].append(side)
                rows["price"].append(price)
                rows["size"].append(1.0)
                rows["seq"].append(seq)
                rows["update_type"].append("snapshot")
        capture_dir.mkdir(parents=True, exist_ok=True)
        for date in {ts.strftime("%Y-%m-%d") for ts, _ in stamps}:
            pq.write_table(pa.table(rows), capture_dir / f"{symbol}_{date}_book.parquet")

    def test_returns_the_snapshot_nearest_at_not_the_newest(self, tmp_path: Path) -> None:
        at = NOW - timedelta(hours=1)  # historical reference timestamp
        self._write_snapshots(
            tmp_path, "XBTUSD", [(at + timedelta(seconds=30), 60000.0), (NOW, 61000.0)]
        )
        book = read_book_at(tmp_path, "XBTUSD", at=at, tolerance_s=120.0)
        assert book is not None
        assert book.best_bid_cents == int((60000.0 - 5.0) * 100)  # the print-time book

    def test_only_later_books_outside_tolerance_returns_none(self, tmp_path: Path) -> None:
        # The exact failure read_latest_book cannot express: coverage exists,
        # but only an hour AFTER ``at`` — must be None, not the live book.
        at = NOW - timedelta(hours=1)
        self._write_snapshots(tmp_path, "XBTUSD", [(NOW, 61000.0)])
        assert read_book_at(tmp_path, "XBTUSD", at=at, tolerance_s=120.0) is None

    def test_nearest_wins_within_the_window(self, tmp_path: Path) -> None:
        at = NOW - timedelta(hours=1)
        self._write_snapshots(
            tmp_path,
            "XBTUSD",
            [(at - timedelta(seconds=90), 59000.0), (at + timedelta(seconds=20), 60000.0)],
        )
        book = read_book_at(tmp_path, "XBTUSD", at=at, tolerance_s=120.0)
        assert book is not None
        assert book.best_bid_cents == int((60000.0 - 5.0) * 100)  # +20s beats -90s

    def test_no_coverage_returns_none(self, tmp_path: Path) -> None:
        assert read_book_at(tmp_path, "XBTUSD", at=NOW, tolerance_s=120.0) is None

    def test_boundary_is_inclusive_to_the_exact_nanosecond(self, tmp_path: Path) -> None:
        """Integer-ns bounds (panel of #1806): a snapshot at exactly ±tolerance
        is IN; one microsecond past is OUT. Float epoch math (~256 ns
        quantization at 2026 epochs) could not promise this."""
        at = NOW
        at_edge = at - timedelta(seconds=120)
        self._write_snapshots(tmp_path, "XBTUSD", [(at_edge, 60000.0)])
        assert read_book_at(tmp_path, "XBTUSD", at=at, tolerance_s=120.0) is not None

        beyond = at - timedelta(seconds=120, microseconds=1)
        self._write_snapshots(tmp_path, "ETHUSD", [(beyond, 3000.0)])
        assert read_book_at(tmp_path, "ETHUSD", at=at, tolerance_s=120.0) is None

    def test_only_earlier_books_outside_tolerance_returns_none(self, tmp_path: Path) -> None:
        # Mirror of the later-books pin: coverage that ENDED before the window.
        at = NOW
        self._write_snapshots(tmp_path, "XBTUSD", [(at - timedelta(minutes=10), 60000.0)])
        assert read_book_at(tmp_path, "XBTUSD", at=at, tolerance_s=120.0) is None

    def test_window_crossing_midnight_finds_the_prior_day_snapshot(self, tmp_path: Path) -> None:
        """`at` just after UTC midnight, nearest snapshot just before it — the
        per-day file iteration (day of at+tolerance + its prior day) must span
        the date boundary in both directions."""
        at = datetime(2026, 7, 3, 0, 0, 30, tzinfo=UTC)
        before_midnight = datetime(2026, 7, 2, 23, 59, 30, tzinfo=UTC)
        self._write_snapshots(tmp_path, "XBTUSD", [(before_midnight, 60000.0)])
        book = read_book_at(tmp_path, "XBTUSD", at=at, tolerance_s=120.0)
        assert book is not None
        assert book.best_bid_cents == int((60000.0 - 5.0) * 100)

    def test_window_crossing_midnight_forward_finds_the_next_day_snapshot(
        self, tmp_path: Path
    ) -> None:
        at = datetime(2026, 7, 2, 23, 59, 30, tzinfo=UTC)
        after_midnight = datetime(2026, 7, 3, 0, 0, 30, tzinfo=UTC)
        self._write_snapshots(tmp_path, "XBTUSD", [(after_midnight, 60000.0)])
        book = read_book_at(tmp_path, "XBTUSD", at=at, tolerance_s=120.0)
        assert book is not None
        assert book.best_bid_cents == int((60000.0 - 5.0) * 100)

    def test_naive_at_is_rejected(self, tmp_path: Path) -> None:
        # A naive datetime would shift the window by the host's UTC offset.
        with pytest.raises(ValueError, match="timezone-aware"):
            read_book_at(tmp_path, "XBTUSD", at=NOW.replace(tzinfo=None), tolerance_s=120.0)

    def test_absurd_tolerance_is_rejected(self, tmp_path: Path) -> None:
        # The two-day file iteration silently under-covers wider windows.
        with pytest.raises(ValueError, match="tolerance_s"):
            read_book_at(tmp_path, "XBTUSD", at=NOW, tolerance_s=86_400.0)
