"""Unit tests for the Kraken public REST LOB polling adapter (S5b venue pivot).

Canned payloads only — no network. Mirrors the Bybit REST adapter tests;
the Kraken-specific behaviors under test are the canonical-alias result
key (request XBTUSD → key XXBTZUSD), the Trades ``since`` cursor, and
the receive-time snapshot stamping.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from sibyl.ingestion.exchange_adapters.kraken_rest_lob import KrakenRestLOBAdapter
from sibyl.ingestion.lob_capture import (
    CaptureConfig,
    NormalizedBookEvent,
    NormalizedTradeEvent,
)


def _config(**overrides: Any) -> CaptureConfig:
    defaults: dict[str, Any] = {
        "exchange": "kraken-rest",
        "symbols": ["XBTUSD"],
        "output_dir": "/tmp/unused",
        "depth_levels": 50,
    }
    defaults.update(overrides)
    return CaptureConfig(**defaults)


def _depth_payload() -> dict[str, Any]:
    # Kraken keys the result by the canonical pair alias, NOT the
    # requested pair name.
    return {
        "error": [],
        "result": {
            "XXBTZUSD": {
                "asks": [
                    ["61910.10000", "0.018", 1783083240],
                    ["61910.90000", "0.010", 1783083211],
                ],
                "bids": [["61910.00000", "1.572", 1783083240]],
            }
        },
    }


def _trades_payload() -> dict[str, Any]:
    # Rows: [price, volume, time_s, side b/s, ordertype, misc, trade_id]
    return {
        "error": [],
        "result": {
            "XXBTZUSD": [
                ["61888.10000", "0.00090143", 1783083403.8377123, "b", "l", "", 103244607],
                ["61887.50000", "0.20000000", 1783083401.1000000, "s", "m", "", 103244606],
            ],
            "last": "1783083403837712364",
        },
    }


class TestParseDepthPayload:
    def test_maps_alias_key_to_requested_symbol(self) -> None:
        adapter = KrakenRestLOBAdapter(_config())
        events = adapter.parse_depth_payload(_depth_payload(), "XBTUSD", ts_ns=123)
        assert events and all(isinstance(e, NormalizedBookEvent) for e in events)
        assert {e.symbol for e in events} == {"XBTUSD"}

    def test_snapshot_semantics_and_sides(self) -> None:
        adapter = KrakenRestLOBAdapter(_config())
        events = adapter.parse_depth_payload(_depth_payload(), "XBTUSD", ts_ns=123)
        assert all(e.update_type == "snapshot" for e in events)
        assert all(e.ts_ns == 123 for e in events)
        bids = [e for e in events if e.side == "bid"]
        asks = [e for e in events if e.side == "ask"]
        assert len(bids) == 1 and len(asks) == 2
        assert bids[0].price == pytest.approx(61910.0)
        assert bids[0].size == pytest.approx(1.572)

    def test_receive_time_stamped_when_no_override(self) -> None:
        adapter = KrakenRestLOBAdapter(_config())
        events = adapter.parse_depth_payload(_depth_payload(), "XBTUSD")
        # Wall-clock ns — sanity: after 2020-01-01 in ns.
        assert all(e.ts_ns > 1_577_836_800 * 10**9 for e in events)

    def test_seq_monotonic_across_payloads(self) -> None:
        adapter = KrakenRestLOBAdapter(_config())
        first = adapter.parse_depth_payload(_depth_payload(), "XBTUSD", ts_ns=1)
        second = adapter.parse_depth_payload(_depth_payload(), "XBTUSD", ts_ns=2)
        seqs = [e.seq for e in first + second]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)

    def test_error_envelope_yields_nothing(self) -> None:
        adapter = KrakenRestLOBAdapter(_config())
        assert adapter.parse_depth_payload({"error": ["EGeneral:Invalid"]}, "XBTUSD") == []
        assert adapter.parse_depth_payload({}, "XBTUSD") == []
        assert adapter.parse_depth_payload({"error": [], "result": {}}, "XBTUSD") == []

    def test_malformed_levels_skipped(self) -> None:
        adapter = KrakenRestLOBAdapter(_config())
        payload = {
            "error": [],
            "result": {
                "XXBTZUSD": {
                    "asks": [["not-a-price", "0.1", 1], ["61910.1"], "junk"],
                    "bids": [["61910.00000", "1.572", 1783083240]],
                }
            },
        }
        events = adapter.parse_depth_payload(payload, "XBTUSD", ts_ns=1)
        assert len(events) == 1 and events[0].side == "bid"


class TestParseTradesPayload:
    def test_trades_parsed_ascending_with_requested_symbol(self) -> None:
        adapter = KrakenRestLOBAdapter(_config())
        events = adapter.parse_trades_payload(_trades_payload(), "XBTUSD")
        assert all(isinstance(e, NormalizedTradeEvent) for e in events)
        assert {e.symbol for e in events} == {"XBTUSD"}
        assert [e.ts_ns for e in events] == sorted(e.ts_ns for e in events)
        assert events[-1].side == "buy" and events[0].side == "sell"
        assert events[-1].trade_id == "103244607"

    def test_cursor_advances_from_result_last(self) -> None:
        adapter = KrakenRestLOBAdapter(_config())
        adapter.parse_trades_payload(_trades_payload(), "XBTUSD")
        assert adapter._trade_cursors["XBTUSD"] == "1783083403837712364"

    def test_error_envelope_yields_nothing_and_keeps_cursor(self) -> None:
        adapter = KrakenRestLOBAdapter(_config())
        adapter.parse_trades_payload(_trades_payload(), "XBTUSD")
        assert adapter.parse_trades_payload({"error": ["EService:Unavailable"]}, "XBTUSD") == []
        assert adapter._trade_cursors["XBTUSD"] == "1783083403837712364"


class TestPollLoop:
    def test_poll_cycle_yields_book_then_trades_and_sends_cursor(self) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []

        async def fake_get(path: str, params: dict[str, Any]) -> dict[str, Any]:
            calls.append((path, dict(params)))
            if path == "/0/public/Depth":
                return _depth_payload()
            return _trades_payload()

        adapter = KrakenRestLOBAdapter(_config(), poll_interval_s=0.01, http_get=fake_get)

        async def collect(n: int) -> list[Any]:
            out: list[Any] = []
            async for evt in adapter:
                out.append(evt)
                if len(out) >= n:
                    break
            return out

        # Two full cycles: 3 book + 2 trade events per cycle.
        events = asyncio.run(asyncio.wait_for(collect(10), timeout=5.0))
        assert len(events) == 10
        trades_calls = [p for path, p in calls if path == "/0/public/Trades"]
        assert "since" not in trades_calls[0]
        assert trades_calls[1]["since"] == "1783083403837712364"
