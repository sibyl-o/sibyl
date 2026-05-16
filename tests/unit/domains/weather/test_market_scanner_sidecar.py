"""Verify weather scanners write `.last_check` sidecars after scan() (Phase B #21).

Per audit D2, weather has no dedicated ingest timer — scans run inside
the paper-trader loop. The sidecar is the only freshness signal that
reaches the dashboard. These tests lock the contract in regression form
so a future scanner refactor doesn't accidentally break the freshness
panel for weather.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.weather.market_scanner import WeatherMarketScanner
from sibyl.monitoring.freshness_sidecar import SIDECAR_NAME, read_last_check_sidecar


@pytest.fixture
def tmp_data_dir(tmp_path: Path, monkeypatch) -> Path:
    """Run with cwd inside tmp_path so `Path("data/weather")` resolves there."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _stub_kalshi_client(events_per_series: int = 2, markets_per_event: int = 1):
    """Minimal AsyncMock client returning canned event/market lists."""
    client = MagicMock()
    client.get_events = AsyncMock(
        return_value=[{"event_ticker": f"EV-{i}"} for i in range(events_per_series)]
    )
    client.get_markets = AsyncMock(
        return_value=[
            # Use a valid Kalshi-shaped weather ticker so the parser succeeds
            {
                "ticker": "KXHIGHCHI-26MAY15-T70",
                "event_ticker": "EV-x",
                "status": "open",
                "yes_bid": 45,
                "yes_ask": 55,
            }
            for _ in range(markets_per_event)
        ]
    )
    return client


def test_market_scanner_writes_sidecar_after_scan(tmp_data_dir: Path):
    scanner = WeatherMarketScanner(_stub_kalshi_client())
    asyncio.run(scanner.scan(series=["KXHIGHCHI"]))

    sidecar_dir = tmp_data_dir / "data" / "weather"
    assert (sidecar_dir / SIDECAR_NAME).is_file(), (
        "WeatherMarketScanner.scan() must write data/weather/.last_check"
    )
    payload = read_last_check_sidecar(sidecar_dir)
    assert payload is not None
    assert payload["source"] == "kalshi_scanner"
    # universe_size = events_searched (2 events for 1 series)
    assert payload["universe_size"] == 2
    # global_records_seen = markets_found (2 events × 1 market each)
    assert payload.get("global_records_seen") == 2
    assert "checked_at" in payload


def test_sidecar_payload_is_valid_json(tmp_data_dir: Path):
    scanner = WeatherMarketScanner(_stub_kalshi_client(events_per_series=1))
    asyncio.run(scanner.scan(series=["KXHIGHNY"]))

    sidecar = tmp_data_dir / "data" / "weather" / SIDECAR_NAME
    raw = sidecar.read_text()
    # Must be parseable JSON dict
    payload = json.loads(raw)
    assert isinstance(payload, dict)


def test_sidecar_written_even_when_no_markets_parse(tmp_data_dir: Path):
    """If a scan finds zero parseable markets, the sidecar still records
    that the scan ran — that's the entire point of the sidecar pattern.
    """
    client = MagicMock()
    client.get_events = AsyncMock(return_value=[{"event_ticker": "EV-1"}])
    client.get_markets = AsyncMock(
        return_value=[{"ticker": "GARBAGE-NOT-A-WEATHER-TICKER", "status": "open"}]
    )
    scanner = WeatherMarketScanner(client)
    asyncio.run(scanner.scan(series=["KXHIGHCHI"]))

    sidecar = tmp_data_dir / "data" / "weather" / SIDECAR_NAME
    assert sidecar.is_file()
    payload = read_last_check_sidecar(sidecar.parent)
    assert payload is not None
    assert payload["tickers_with_signals"] == 0
