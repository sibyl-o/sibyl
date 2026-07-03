"""Unit tests for the Bybit REST polling LOB adapter (S5b).

No network: canned v5 payloads + injected http_get transport.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from sibyl.ingestion.exchange_adapters import BybitRestLOBAdapter, build_adapter
from sibyl.ingestion.lob_capture import (
    CaptureConfig,
    LOBCapturer,
    NormalizedBookEvent,
    NormalizedTradeEvent,
)


def _mk_config(tmp_path: Path, **overrides) -> CaptureConfig:
    kwargs: dict = dict(
        exchange="bybit-rest",
        symbols=["BTCUSDT"],
        output_dir=tmp_path,
        depth_levels=5,
        rotate_daily=True,
        flush_interval_s=0.05,
    )
    kwargs.update(overrides)
    return CaptureConfig(**kwargs)


def _orderbook_payload() -> dict[str, Any]:
    """Canned Bybit v5 GET /v5/market/orderbook response (linear)."""
    return {
        "retCode": 0,
        "retMsg": "OK",
        "result": {
            "s": "BTCUSDT",
            "b": [["65432.10", "1.5"], ["65431.90", "2.0"]],
            "a": [["65432.30", "0.75"], ["65432.50", "3.25"]],
            "ts": 1_700_000_000_123,
            "u": 12345,
            "seq": 98765,
        },
        "time": 1_700_000_000_125,
    }


def _trades_payload() -> dict[str, Any]:
    """Canned Bybit v5 GET /v5/market/recent-trade response (newest first)."""
    return {
        "retCode": 0,
        "retMsg": "OK",
        "result": {
            "category": "linear",
            "list": [
                {
                    "execId": "t2",
                    "symbol": "BTCUSDT",
                    "price": "65432.40",
                    "size": "0.25",
                    "side": "Sell",
                    "time": "1700000000200",
                },
                {
                    "execId": "t1",
                    "symbol": "BTCUSDT",
                    "price": "65432.20",
                    "size": "0.10",
                    "side": "Buy",
                    "time": "1700000000100",
                },
            ],
        },
    }


class TestParseOrderbookPayload:
    def test_maps_canned_payload_to_snapshot_events(self, tmp_path: Path) -> None:
        adapter = BybitRestLOBAdapter(_mk_config(tmp_path))
        events = adapter.parse_orderbook_payload(_orderbook_payload())

        assert len(events) == 4
        assert all(isinstance(e, NormalizedBookEvent) for e in events)
        assert all(e.symbol == "BTCUSDT" for e in events)
        assert all(e.update_type == "snapshot" for e in events)
        # ts is milliseconds → nanoseconds
        assert all(e.ts_ns == 1_700_000_000_123 * 1_000_000 for e in events)

        bids = [e for e in events if e.side == "bid"]
        asks = [e for e in events if e.side == "ask"]
        assert [(b.price, b.size) for b in bids] == [(65432.10, 1.5), (65431.90, 2.0)]
        assert [(a.price, a.size) for a in asks] == [(65432.30, 0.75), (65432.50, 3.25)]

        # seq is monotonically increasing across events
        seqs = [e.seq for e in events]
        assert seqs == sorted(seqs)
        assert len(set(seqs)) == len(seqs)

    def test_nonzero_ret_code_yields_no_events(self, tmp_path: Path) -> None:
        adapter = BybitRestLOBAdapter(_mk_config(tmp_path))
        payload = _orderbook_payload()
        payload["retCode"] = 10006  # rate limited
        assert adapter.parse_orderbook_payload(payload) == []

    def test_malformed_payloads_yield_no_events(self, tmp_path: Path) -> None:
        adapter = BybitRestLOBAdapter(_mk_config(tmp_path))
        assert adapter.parse_orderbook_payload({}) == []
        assert adapter.parse_orderbook_payload({"result": None}) == []
        assert adapter.parse_orderbook_payload({"result": {"s": ""}}) == []
        # Bad levels are skipped, good ones survive
        payload = _orderbook_payload()
        payload["result"]["b"] = [["not-a-price", "1"], ["100.0", "1.0"]]
        events = adapter.parse_orderbook_payload(payload)
        assert [(e.side, e.price) for e in events if e.side == "bid"] == [("bid", 100.0)]


class TestParseTradesPayload:
    def test_maps_canned_payload_time_ascending(self, tmp_path: Path) -> None:
        adapter = BybitRestLOBAdapter(_mk_config(tmp_path))
        events = adapter.parse_trades_payload(_trades_payload())

        assert len(events) == 2
        assert all(isinstance(e, NormalizedTradeEvent) for e in events)
        # Newest-first payload emitted oldest-first
        assert [e.trade_id for e in events] == ["t1", "t2"]
        assert events[0].side == "buy"
        assert events[0].price == 65432.20
        assert events[0].size == 0.10
        assert events[0].ts_ns == 1_700_000_000_100 * 1_000_000
        assert events[1].side == "sell"

    def test_dedupes_exec_ids_across_polls(self, tmp_path: Path) -> None:
        adapter = BybitRestLOBAdapter(_mk_config(tmp_path))
        first = adapter.parse_trades_payload(_trades_payload())
        assert len(first) == 2

        # Second poll overlaps: t2 already seen, t3 is new.
        payload = _trades_payload()
        payload["result"]["list"] = [
            {
                "execId": "t3",
                "symbol": "BTCUSDT",
                "price": "65433.00",
                "size": "0.5",
                "side": "Buy",
                "time": "1700000000300",
            },
            payload["result"]["list"][0],  # t2 again
        ]
        second = adapter.parse_trades_payload(payload)
        assert [e.trade_id for e in second] == ["t3"]

    def test_nonzero_ret_code_yields_no_events(self, tmp_path: Path) -> None:
        adapter = BybitRestLOBAdapter(_mk_config(tmp_path))
        payload = _trades_payload()
        payload["retCode"] = 10001
        assert adapter.parse_trades_payload(payload) == []


class TestBuildAdapter:
    def test_factory_maps_bybit_rest_key(self, tmp_path: Path) -> None:
        adapter = build_adapter(_mk_config(tmp_path))
        assert isinstance(adapter, BybitRestLOBAdapter)

    def test_factory_maps_underscore_alias(self, tmp_path: Path) -> None:
        adapter = build_adapter(_mk_config(tmp_path, exchange="bybit_rest"))
        assert isinstance(adapter, BybitRestLOBAdapter)


class TestPollingLoop:
    @pytest.mark.asyncio
    async def test_polls_and_yields_events_via_injected_transport(self, tmp_path: Path) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []

        async def fake_get(path: str, params: dict[str, Any]) -> dict[str, Any]:
            calls.append((path, params))
            if path.endswith("orderbook"):
                return _orderbook_payload()
            return _trades_payload()

        adapter = BybitRestLOBAdapter(_mk_config(tmp_path), poll_interval_s=0.01, http_get=fake_get)

        events = []
        async for evt in adapter:
            events.append(evt)
            if len(events) >= 6:  # 4 book + 2 trades = first full cycle
                break

        book_paths = [p for p, _ in calls if p.endswith("orderbook")]
        trade_paths = [p for p, _ in calls if p.endswith("recent-trade")]
        assert book_paths and trade_paths
        # Public market endpoints, category=linear, no auth params
        assert calls[0][1]["category"] == "linear"
        assert calls[0][1]["symbol"] == "BTCUSDT"
        assert len([e for e in events if isinstance(e, NormalizedBookEvent)]) == 4
        assert len([e for e in events if isinstance(e, NormalizedTradeEvent)]) == 2

    @pytest.mark.asyncio
    async def test_transport_errors_back_off_and_recover(self, tmp_path: Path) -> None:
        state = {"calls": 0}

        async def flaky_get(path: str, params: dict[str, Any]) -> dict[str, Any]:
            state["calls"] += 1
            if state["calls"] == 1:
                raise ConnectionError("boom")
            if path.endswith("orderbook"):
                return _orderbook_payload()
            return _trades_payload()

        adapter = BybitRestLOBAdapter(
            _mk_config(tmp_path), poll_interval_s=0.01, http_get=flaky_get, max_backoff_s=0.02
        )

        events = []
        async for evt in adapter:
            events.append(evt)
            if len(events) >= 4:
                break

        # First call errored (whole-symbol cycle skipped), adapter kept
        # going and the next cycle's orderbook poll succeeded.
        assert state["calls"] >= 2
        assert len(events) == 4
        assert all(isinstance(e, NormalizedBookEvent) for e in events)

    @pytest.mark.asyncio
    async def test_capture_roundtrip_rest_adapter_to_parquet(self, tmp_path: Path) -> None:
        """Runner flush round-trip: REST poll → LOBCapturer → per-day parquet."""

        async def fake_get(path: str, params: dict[str, Any]) -> dict[str, Any]:
            if path.endswith("orderbook"):
                return _orderbook_payload()
            return _trades_payload()

        cfg = _mk_config(tmp_path)

        def factory(c: CaptureConfig) -> BybitRestLOBAdapter:
            return BybitRestLOBAdapter(c, poll_interval_s=0.01, http_get=fake_get)

        async with LOBCapturer(cfg, adapter_factory=factory) as cap:
            run_task = asyncio.create_task(cap.run())
            await asyncio.sleep(0.2)
            await cap.stop()
            try:
                await asyncio.wait_for(run_task, timeout=1.0)
            except asyncio.CancelledError:
                pass

        book_files = list(tmp_path.glob("BTCUSDT_*_book.parquet"))
        trade_files = list(tmp_path.glob("BTCUSDT_*_trades.parquet"))
        assert len(book_files) == 1
        assert len(trade_files) == 1

        book = pq.read_table(book_files[0]).to_pydict()
        assert set(book["update_type"]) == {"snapshot"}
        assert set(book["symbol"]) == {"BTCUSDT"}
        assert 65432.10 in book["price"]

        trades = pq.read_table(trade_files[0]).to_pydict()
        # execId dedup: repeated polls of the same canned payload write once
        assert sorted(trades["trade_id"]) == ["t1", "t2"]
