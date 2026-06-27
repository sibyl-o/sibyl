"""Tests for scripts/spot_prices_service.py — the spot-price IPC writer."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

# Load the script as a module by file path (it lives under scripts/, not src/).
SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "spot_prices_service.py"
_spec = importlib.util.spec_from_file_location("spot_prices_service", SCRIPT_PATH)
_mod = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
assert _spec is not None and _spec.loader is not None
_spec.loader.exec_module(_mod)


class _FakeMD:
    """Minimal MarketData stand-in (script only reads last_price_cents)."""

    def __init__(self, last_price_cents: int) -> None:
        self.last_price_cents = last_price_cents


@pytest.fixture
def temp_ipc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the module's IPC paths at a tmp dir for isolation."""
    monkeypatch.setattr(_mod, "IPC_DIR", tmp_path)
    monkeypatch.setattr(_mod, "SPOT_FILE", tmp_path / "spot_prices.json")
    monkeypatch.setattr(_mod, "CHAIN_FILE", tmp_path / "options_chain.json")
    return tmp_path


@pytest.fixture
def temp_universe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    universe = tmp_path / "festina_universe.txt"
    universe.write_text("AAPL\nMSFT\n# comment line\n\nNVDA\n")
    monkeypatch.setattr(_mod, "UNIVERSE_FILE", universe)
    return universe


class TestLoadUniverse:
    def test_universe_file_only(self, temp_ipc: Path, temp_universe: Path) -> None:
        result = _mod._load_universe()
        assert result == ["AAPL", "MSFT", "NVDA"]

    def test_universe_plus_chain(self, temp_ipc: Path, temp_universe: Path) -> None:
        chain = {
            "tickers": [
                {"underlying": "SPY", "contracts": []},
                {"underlying": "AAPL", "contracts": []},  # overlap, dedupe
                {"underlying": "TSLA", "contracts": []},
            ]
        }
        (temp_ipc / "options_chain.json").write_text(json.dumps(chain))
        result = _mod._load_universe()
        assert result == ["AAPL", "MSFT", "NVDA", "SPY", "TSLA"]

    def test_corrupt_chain_falls_back(self, temp_ipc: Path, temp_universe: Path) -> None:
        (temp_ipc / "options_chain.json").write_text("not json")
        result = _mod._load_universe()
        assert result == ["AAPL", "MSFT", "NVDA"]


class TestFetchQuotes:
    @pytest.mark.asyncio
    async def test_drops_zero_or_negative_prices(self) -> None:
        client = AsyncMock()
        client.get_batch_quotes.return_value = {
            "AAPL": _FakeMD(24850),  # $248.50
            "MSFT": _FakeMD(43012),
            "DEAD": _FakeMD(0),  # delisted / no quote
            "BORK": _FakeMD(-100),  # corrupt
        }
        result = await _mod._fetch_quotes(client, ["AAPL", "MSFT", "DEAD", "BORK"])
        assert result == {"AAPL": 248.50, "MSFT": 430.12}


class TestBuildPayload:
    def test_shape_matches_ocaml_reader_contract(self) -> None:
        payload = _mod.build_payload({"AAPL": 248.50})
        assert payload["source"] == "alpaca"
        assert payload["prices"] == {"AAPL": 248.50}
        # ISO-8601 UTC string, ends in Z (not +00:00)
        assert payload["as_of"].endswith("Z")
        assert "T" in payload["as_of"]


class TestRunOnce:
    @pytest.mark.asyncio
    async def test_writes_atomic_file(self, temp_ipc: Path, temp_universe: Path) -> None:
        client = AsyncMock()
        client.get_batch_quotes.return_value = {
            "AAPL": _FakeMD(24850),
            "MSFT": _FakeMD(43012),
            "NVDA": _FakeMD(11525),
        }
        n = await _mod.run_once(client)
        assert n == 3
        out = temp_ipc / "spot_prices.json"
        assert out.exists()
        payload = json.loads(out.read_text())
        assert payload["prices"] == {"AAPL": 248.50, "MSFT": 430.12, "NVDA": 115.25}
        # tmp file should not linger after rename
        assert not (temp_ipc / "spot_prices.json.tmp").exists()

    @pytest.mark.asyncio
    async def test_empty_universe_returns_zero(
        self,
        temp_ipc: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Point UNIVERSE_FILE at a non-existent path and ensure no chain.
        monkeypatch.setattr(_mod, "UNIVERSE_FILE", tmp_path / "absent.txt")
        client = AsyncMock()
        n = await _mod.run_once(client)
        assert n == 0
        # No file should be written
        assert not (temp_ipc / "spot_prices.json").exists()
        # The client should never be called when the universe is empty
        client.get_batch_quotes.assert_not_called()

    @pytest.mark.asyncio
    async def test_total_outage_preserves_last_good_and_alarms(
        self, temp_ipc: Path, temp_universe: Path
    ) -> None:
        """A feed-wide outage (every symbol fails) must NOT clobber the
        last-good spot file with empties, and MUST drive the health monitor
        loud once the streak crosses the warning threshold."""
        from sibyl.monitoring.feed_health import FeedHealthMonitor

        # Seed a last-good file the outage must preserve.
        last_good = {"source": "alpaca", "prices": {"AAPL": 100.0}}
        spot = temp_ipc / "spot_prices.json"
        spot.write_text(json.dumps(last_good))

        # quotes/latest hard-fails for ALL symbols → batch returns {} after the
        # per-symbol fallback also fails (mirrors get_batch_quotes' behavior).
        client = AsyncMock()
        client.get_batch_quotes.return_value = {}

        notifier_calls: list[dict] = []

        class _FakeNotifier:
            async def notify(self, *, event_type, message, details, severity):  # type: ignore[no-untyped-def]
                notifier_calls.append({"severity": severity, "message": message})
                return True

        monitor = FeedHealthMonitor(
            "alpaca_spot",
            warning_threshold=2,
            critical_threshold=4,
            state_path=temp_ipc / "spot_prices_health.json",
            notifier=_FakeNotifier(),
        )

        # Two consecutive total-outage cycles → YELLOW + a warning alert.
        n1 = await _mod.run_once(client, monitor)
        n2 = await _mod.run_once(client, monitor)
        assert n1 == 0 and n2 == 0

        # The last-good file is untouched — NOT overwritten with empties.
        assert json.loads(spot.read_text()) == last_good

        # The outage is loud: state degraded + a structured webhook fired.
        assert monitor.state == "yellow"
        assert [c["severity"] for c in notifier_calls] == ["warning"]

        # And a machine-readable health artifact exists for the dashboard.
        health = json.loads((temp_ipc / "spot_prices_health.json").read_text())
        assert health["state"] == "yellow"
        assert health["last_classification"] == "outage"
