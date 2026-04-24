"""Unit test: scripts/funding_arb_runner.py emits alerts when spread > 2×fee."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "funding_arb_runner",
    Path(__file__).resolve().parents[3] / "scripts" / "funding_arb_runner.py",
)
assert spec is not None and spec.loader is not None
funding_arb_runner = importlib.util.module_from_spec(spec)
sys.modules["funding_arb_runner"] = funding_arb_runner
try:
    spec.loader.exec_module(funding_arb_runner)
except ImportError as exc:  # noqa: BLE001
    pytest.skip(f"funding_arb_runner import failed: {exc}", allow_module_level=True)


def test_scan_alerts_writes_row_when_spread_exceeds_threshold(tmp_path: Path) -> None:
    alerts_path = tmp_path / "funding_arb" / "alerts.jsonl"
    now = datetime(2026, 4, 24, 12, 0, 0, tzinfo=UTC)

    # 3 bps taker fee → threshold is 6 bps. Supply 10 bps spread.
    rates_a = {"BTCUSDT": 0.0010, "ETHUSDT": 0.00005}  # big divergence / tight
    rates_b = {"BTCUSDT": 0.0000, "ETHUSDT": 0.00002}

    alerts = funding_arb_runner._scan_alerts(
        rates_a,
        rates_b,
        venue_a="bybit",
        venue_b="alt",
        taker_fee=0.0003,
        now=now,
        alerts_path=alerts_path,
    )
    assert len(alerts) == 1
    assert alerts[0].symbol == "BTCUSDT"
    assert alerts[0].direction == "long_b_short_a"
    lines = alerts_path.read_text().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["symbol"] == "BTCUSDT"
    assert row["venue_a"] == "bybit"


def test_scan_alerts_skips_missing_counterpart(tmp_path: Path) -> None:
    alerts_path = tmp_path / "funding_arb" / "alerts.jsonl"
    now = datetime(2026, 4, 24, tzinfo=UTC)
    rates_a = {"BTCUSDT": 0.001}
    rates_b: dict[str, float] = {}
    alerts = funding_arb_runner._scan_alerts(
        rates_a,
        rates_b,
        venue_a="bybit",
        venue_b="alt",
        taker_fee=0.0003,
        now=now,
        alerts_path=alerts_path,
    )
    assert alerts == []
    assert not alerts_path.exists()


def test_cycle_handles_missing_exchanges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no bybit/alt credentials or network, cycle returns zero alerts, no raise."""

    async def _empty(_symbols: list[str]) -> dict[str, float]:
        return {}

    monkeypatch.setattr(funding_arb_runner, "_fetch_bybit_rates", _empty)
    monkeypatch.setattr(funding_arb_runner, "_fetch_alt_rates", _empty)
    result = asyncio.run(
        funding_arb_runner._cycle(
            data_dir=tmp_path,
            taker_fee=0.0003,
            run_orchestrator=False,
        )
    )
    assert result["alerts_emitted"] == 0
