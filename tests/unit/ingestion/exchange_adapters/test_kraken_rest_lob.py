"""Unit tests for the Kraken public REST LOB polling adapter (S5b venue pivot).

Canned payloads only — no network. Mirrors the Bybit REST adapter tests;
the Kraken-specific behaviors under test are the canonical-alias result
key (request XBTUSD → key XXBTZUSD), the Trades ``since`` cursor, the
first-poll backfill suppression, the bounded per-symbol trade dedup, and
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


def _new_trades_payload() -> dict[str, Any]:
    """A trades payload with a fresh trade ID — simulates genuinely new trades."""
    return {
        "error": [],
        "result": {
            "XXBTZUSD": [
                ["61900.00000", "0.05000000", 1783083500.0000000, "b", "l", "", 103244608],
            ],
            "last": "1783083500000000000",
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

        # After the fix: cycle 1 suppresses trade events (prior_cursor was None).
        # fake_get always returns the same trade IDs, so the dedup also drops all
        # subsequent cycles' trades (same fingerprints). Collecting 7 events spans
        # exactly 2 full book cycles (6 events) + the first book event of cycle 3.
        # The Trades call for cycle N fires between cycle N's book yields and the
        # sleep; cycle 2's Trades call (trades_calls[1]) is guaranteed completed
        # only after we receive the first yield of cycle 3 (event 7).
        events = asyncio.run(asyncio.wait_for(collect(7), timeout=5.0))
        assert len(events) == 7
        assert all(isinstance(e, NormalizedBookEvent) for e in events)
        trades_calls = [p for path, p in calls if path == "/0/public/Trades"]
        assert "since" not in trades_calls[0]
        assert trades_calls[1]["since"] == "1783083403837712364"

    def test_second_poll_new_trades_are_emitted(self) -> None:
        """After first-poll suppression, genuinely new trades on second poll are emitted."""
        trades_call_count = 0

        async def fake_get(path: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal trades_call_count
            if path == "/0/public/Depth":
                return _depth_payload()
            trades_call_count += 1
            # First Trades call: seed cursor with historical trades (suppressed by _iter).
            # Second+ Trades call: return genuinely new trade (different ID).
            return _trades_payload() if trades_call_count == 1 else _new_trades_payload()

        adapter = KrakenRestLOBAdapter(_config(), poll_interval_s=0.01, http_get=fake_get)

        async def collect(n: int) -> list[Any]:
            out: list[Any] = []
            async for evt in adapter:
                out.append(evt)
                if len(out) >= n:
                    break
            return out

        # Collect 7 events: 3 (cycle1 book only) + 3 (cycle2 book) + 1 (new trade)
        events = asyncio.run(asyncio.wait_for(collect(7), timeout=5.0))
        trade_evts = [e for e in events if isinstance(e, NormalizedTradeEvent)]
        assert len(trade_evts) >= 1
        assert trade_evts[0].trade_id == "103244608"


class TestFirstPollSuppression:
    """First Trades poll (cursor-less) must seed the cursor but emit no trade events."""

    def _make_adapter_with_fake(self) -> tuple[KrakenRestLOBAdapter, list[Any]]:
        collected: list[Any] = []

        async def fake_get(path: str, params: dict[str, Any]) -> dict[str, Any]:
            if path == "/0/public/Depth":
                return _depth_payload()
            return _trades_payload()

        adapter = KrakenRestLOBAdapter(_config(), poll_interval_s=0.01, http_get=fake_get)
        return adapter, collected

    def test_first_poll_seeds_cursor_emits_no_trades(self) -> None:
        """First Trades fetch: zero trade events yielded; cursor IS seeded."""
        adapter, _ = self._make_adapter_with_fake()

        async def collect_four() -> list[Any]:
            out: list[Any] = []
            async for evt in adapter:
                out.append(evt)
                # 3 events = full cycle 1 book; event 4 = first book of cycle 2,
                # meaning cycle 1's Trades call (and cursor seed) has completed.
                if len(out) >= 4:
                    break
            return out

        events = asyncio.run(asyncio.wait_for(collect_four(), timeout=5.0))
        book_evts = [e for e in events if isinstance(e, NormalizedBookEvent)]
        trade_evts = [e for e in events if isinstance(e, NormalizedTradeEvent)]
        assert len(book_evts) == 4
        assert len(trade_evts) == 0  # cycle 1 trades suppressed
        # Cursor must be seeded despite trade suppression.
        assert adapter._trade_cursors.get("XBTUSD") == "1783083403837712364"

    def test_fresh_adapter_restart_also_suppresses(self) -> None:
        """A new adapter instance (simulating a restart) equally suppresses first poll."""
        _, __ = self._make_adapter_with_fake()
        # Independent adapter — no shared state.
        adapter2, _ = self._make_adapter_with_fake()

        async def collect_four() -> list[Any]:
            out: list[Any] = []
            async for evt in adapter2:
                out.append(evt)
                if len(out) >= 4:
                    break
            return out

        events = asyncio.run(asyncio.wait_for(collect_four(), timeout=5.0))
        trade_evts = [e for e in events if isinstance(e, NormalizedTradeEvent)]
        assert len(trade_evts) == 0
        assert adapter2._trade_cursors.get("XBTUSD") == "1783083403837712364"


class TestTradeDedup:
    """Bounded per-symbol dedup must drop already-seen fingerprints."""

    def test_boundary_trade_deduplicated_on_second_parse(self) -> None:
        """A trade re-returned by parse (e.g. inclusive-edge) is silently dropped."""
        adapter = KrakenRestLOBAdapter(_config())
        first = adapter.parse_trades_payload(_trades_payload(), "XBTUSD")
        assert len(first) == 2  # both trades are new
        # Second parse with the same payload: both fingerprints already seen.
        second = adapter.parse_trades_payload(_trades_payload(), "XBTUSD")
        assert len(second) == 0

    def test_new_trade_on_second_parse_passes_dedup(self) -> None:
        """Genuinely new trade on second parse is NOT filtered."""
        adapter = KrakenRestLOBAdapter(_config())
        adapter.parse_trades_payload(_trades_payload(), "XBTUSD")
        second = adapter.parse_trades_payload(_new_trades_payload(), "XBTUSD")
        assert len(second) == 1
        assert second[0].trade_id == "103244608"

    def test_dedup_is_per_symbol(self) -> None:
        """Dedup state for one symbol does not bleed into another."""
        adapter = KrakenRestLOBAdapter(_config(symbols=["XBTUSD", "ETHUSD"]))
        adapter.parse_trades_payload(_trades_payload(), "XBTUSD")
        # Same payload under a different symbol should NOT be filtered.
        ethusd_events = adapter.parse_trades_payload(_trades_payload(), "ETHUSD")
        assert len(ethusd_events) == 2

    def test_dedup_cache_bounded_evicts_oldest(self) -> None:
        """Cache evicts oldest entries when _DEDUP_MAXLEN is exceeded."""
        from sibyl.ingestion.exchange_adapters.kraken_rest_lob import _DEDUP_MAXLEN

        adapter = KrakenRestLOBAdapter(_config())
        # Inject synthetic fingerprints to fill the cache beyond the limit.
        from collections import OrderedDict

        fake_seen: OrderedDict[str, None] = OrderedDict()
        for i in range(_DEDUP_MAXLEN):
            fake_seen[f"synthetic-{i}"] = None
        adapter._trade_dedup["XBTUSD"] = fake_seen
        # Now parse a real trade with a new fingerprint — it must be admitted and
        # the cache must not grow past _DEDUP_MAXLEN + 1 transiently (evict happens).
        events = adapter.parse_trades_payload(_new_trades_payload(), "XBTUSD")
        assert len(events) == 1
        assert len(adapter._trade_dedup["XBTUSD"]) <= _DEDUP_MAXLEN
        # The oldest synthetic fingerprint should have been evicted.
        assert "synthetic-0" not in adapter._trade_dedup["XBTUSD"]


class TestFallbackTradeId:
    """Richer fallback trade_id must produce distinct ids for same-ns trades."""

    def test_same_ns_different_price_get_distinct_ids(self) -> None:
        """Two trades with no id sharing the same timestamp but differing in price
        must get distinct trade_id values and both survive dedup."""
        adapter = KrakenRestLOBAdapter(_config())
        payload: dict[str, Any] = {
            "error": [],
            "result": {
                "XXBTZUSD": [
                    ["61900.10", "0.1", 1783083403.0, "b", "l", "", None],
                    ["61900.20", "0.2", 1783083403.0, "b", "l", "", None],
                ],
                "last": "1783083403000000000",
            },
        }
        events = adapter.parse_trades_payload(payload, "XBTUSD")
        assert len(events) == 2
        ids = {e.trade_id for e in events}
        assert len(ids) == 2  # distinct — no collision

    def test_same_ns_different_size_get_distinct_ids(self) -> None:
        """Two trades with same ts, same price, but different size also get distinct ids."""
        adapter = KrakenRestLOBAdapter(_config())
        payload: dict[str, Any] = {
            "error": [],
            "result": {
                "XXBTZUSD": [
                    ["61900.10", "0.100000", 1783083403.0, "b", "l", "", None],
                    ["61900.10", "0.200000", 1783083403.0, "s", "l", "", None],
                ],
                "last": "1783083403000000001",
            },
        }
        events = adapter.parse_trades_payload(payload, "XBTUSD")
        assert len(events) == 2
        ids = {e.trade_id for e in events}
        assert len(ids) == 2

    def test_explicit_trade_id_used_when_present(self) -> None:
        """When a trade_id is present in the record, it is used verbatim."""
        adapter = KrakenRestLOBAdapter(_config())
        events = adapter.parse_trades_payload(_trades_payload(), "XBTUSD")
        ids = {e.trade_id for e in events}
        assert "103244607" in ids
        assert "103244606" in ids


class TestFloatCursor:
    """Float `last` cursor must not cause an infinite re-poll."""

    def test_float_last_seeds_cursor(self) -> None:
        """parse_trades_payload accepts a float `last` and records a non-empty cursor."""
        adapter = KrakenRestLOBAdapter(_config())
        payload: dict[str, Any] = {
            "error": [],
            "result": {
                "XXBTZUSD": [
                    ["61900.00000", "0.1", 1783083403.0, "b", "l", "", 999],
                ],
                "last": 1783083403000000000.0,  # float, not string
            },
        }
        adapter.parse_trades_payload(payload, "XBTUSD")
        cursor = adapter._trade_cursors.get("XBTUSD")
        assert cursor is not None and cursor != ""  # cursor was advanced

    def test_float_last_does_not_block_subsequent_cursor(self) -> None:
        """After a float `last`, a subsequent string `last` still updates the cursor."""
        adapter = KrakenRestLOBAdapter(_config())
        float_payload: dict[str, Any] = {
            "error": [],
            "result": {
                "XXBTZUSD": [
                    ["61900.00000", "0.1", 1783083403.0, "b", "l", "", 999],
                ],
                "last": 1783083403000000000.0,
            },
        }
        adapter.parse_trades_payload(float_payload, "XBTUSD")
        # Second call with string last — should overwrite cursor cleanly.
        adapter.parse_trades_payload(_new_trades_payload(), "XBTUSD")
        assert adapter._trade_cursors["XBTUSD"] == "1783083500000000000"
