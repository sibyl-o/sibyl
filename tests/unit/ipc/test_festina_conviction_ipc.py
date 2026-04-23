"""Tests for FestinaConviction IPC round-trip and DXBridge I/O.

The conviction IPC is what gates OCaml's CSP strategy per ADR-002, so a
break in the Python side would silently let CSP fall back to its autonomous
IV-rank-only behavior. Round-trip + atomic-write coverage here is the
Python-side fence; the OCaml side is covered by dune tests.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.ipc.bridge import DXBridge
from sibyl.ipc.message import (
    FestinaConviction,
    FestinaConvictionQueue,
    festina_conviction_queue_from_json,
    to_json,
)


@pytest.fixture
def bridge(tmp_path: Path) -> DXBridge:
    return DXBridge(base_dir=str(tmp_path / "sibyl-dx"))


def _make_conviction(ticker: str = "MSFT", **overrides: object) -> FestinaConviction:
    defaults = dict(
        ticker=ticker,
        verdict="HOLD",
        composite=0.72,
        target_weight=0.05,
        sector="Information Technology",
    )
    defaults.update(overrides)
    return FestinaConviction(**defaults)  # type: ignore[arg-type]


class TestFestinaConvictionRoundtrip:
    def test_round_trip_preserves_all_fields(self):
        q = FestinaConvictionQueue(
            tickers=[_make_conviction("MSFT"), _make_conviction("AAPL", composite=0.81)],
            run_id=42,
            updated_at="2026-04-19T12:34:56.123456Z",
        )
        restored = festina_conviction_queue_from_json(json.loads(to_json(q)))
        assert restored.run_id == 42
        assert restored.updated_at == "2026-04-19T12:34:56.123456Z"
        assert len(restored.tickers) == 2
        assert restored.tickers[0].ticker == "MSFT"
        assert restored.tickers[0].composite == pytest.approx(0.72)
        assert restored.tickers[1].composite == pytest.approx(0.81)

    def test_empty_queue(self):
        q = FestinaConvictionQueue(tickers=[], run_id=1, updated_at="2026-04-19T00:00:00.000000Z")
        restored = festina_conviction_queue_from_json(json.loads(to_json(q)))
        assert restored.tickers == []
        assert restored.run_id == 1


class TestFestinaConvictionBridge:
    def test_write_then_read(self, bridge: DXBridge):
        q = FestinaConvictionQueue(
            tickers=[_make_conviction("NVDA", verdict="WATCH", composite=0.45)],
            run_id=7,
            updated_at="2026-04-19T12:00:00.000000Z",
        )
        bridge.write_festina_conviction(q)
        got = bridge.read_festina_conviction()
        assert got is not None
        assert got.run_id == 7
        assert got.tickers[0].ticker == "NVDA"
        assert got.tickers[0].verdict == "WATCH"

    def test_read_missing_returns_none(self, bridge: DXBridge):
        # Fresh bridge has no festina_conviction file yet.
        assert bridge.read_festina_conviction() is None

    def test_write_overwrites(self, bridge: DXBridge):
        bridge.write_festina_conviction(
            FestinaConvictionQueue(
                tickers=[_make_conviction("MSFT")],
                run_id=1,
                updated_at="2026-04-19T00:00:00.000000Z",
            )
        )
        bridge.write_festina_conviction(
            FestinaConvictionQueue(
                tickers=[_make_conviction("AAPL"), _make_conviction("GOOGL")],
                run_id=2,
                updated_at="2026-04-19T01:00:00.000000Z",
            )
        )
        got = bridge.read_festina_conviction()
        assert got is not None
        assert got.run_id == 2
        assert len(got.tickers) == 2
        assert {t.ticker for t in got.tickers} == {"AAPL", "GOOGL"}

    def test_write_persists_on_disk_as_json(self, bridge: DXBridge):
        q = FestinaConvictionQueue(
            tickers=[_make_conviction("MSFT", sector="Information Technology")],
            run_id=99,
            updated_at="2026-04-19T12:00:00.000000Z",
        )
        bridge.write_festina_conviction(q)
        raw = (bridge.base_dir / "festina_conviction.json").read_text()
        on_disk = json.loads(raw)
        assert on_disk["run_id"] == 99
        assert on_disk["tickers"][0]["sector"] == "Information Technology"
