"""Tests for scripts/heartbeat_watcher.py."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

# scripts/ isn't a Python package — load the module by path so tests
# don't depend on PYTHONPATH gymnastics.
_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "heartbeat_watcher.py"
_spec = importlib.util.spec_from_file_location("heartbeat_watcher", _SCRIPT)
assert _spec is not None and _spec.loader is not None
heartbeat_watcher = importlib.util.module_from_spec(_spec)
sys.modules["heartbeat_watcher"] = heartbeat_watcher
_spec.loader.exec_module(heartbeat_watcher)
check_heartbeats = heartbeat_watcher.check_heartbeats


def _create_heartbeat(path: Path, age_seconds: float) -> None:
    """Create a heartbeat file whose mtime is age_seconds in the past."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("test\n")
    target = time.time() - age_seconds
    os.utime(path, (target, target))


@pytest.fixture
def tmp_alert(tmp_path: Path) -> Path:
    return tmp_path / "alerts.jsonl"


class TestHeartbeatWatcher:
    def test_no_heartbeats_returns_zero_no_alert(self, tmp_path: Path, tmp_alert: Path) -> None:
        n = check_heartbeats(
            glob_dir=tmp_path,
            glob_pattern="sibyl-heartbeat-*",
            staleness_s=120.0,
            alert_path=tmp_alert,
        )
        assert n == 0
        assert not tmp_alert.exists()

    def test_fresh_heartbeat_no_alert(self, tmp_path: Path, tmp_alert: Path) -> None:
        _create_heartbeat(tmp_path / "sibyl-heartbeat-nhl", age_seconds=10.0)
        n = check_heartbeats(
            glob_dir=tmp_path,
            glob_pattern="sibyl-heartbeat-*",
            staleness_s=120.0,
            alert_path=tmp_alert,
        )
        assert n == 0
        assert not tmp_alert.exists()

    def test_stale_heartbeat_writes_alert(self, tmp_path: Path, tmp_alert: Path) -> None:
        _create_heartbeat(tmp_path / "sibyl-heartbeat-nhl", age_seconds=300.0)
        n = check_heartbeats(
            glob_dir=tmp_path,
            glob_pattern="sibyl-heartbeat-*",
            staleness_s=120.0,
            alert_path=tmp_alert,
        )
        assert n == 1
        assert tmp_alert.exists()
        line = tmp_alert.read_text().strip()
        entry = json.loads(line)
        assert entry["level"] == "CRITICAL"
        assert entry["type"] == "heartbeat_stale"
        assert entry["details"]["service"] == "nhl"
        assert entry["details"]["age_seconds"] >= 300.0

    def test_mixed_fresh_and_stale(self, tmp_path: Path, tmp_alert: Path) -> None:
        _create_heartbeat(tmp_path / "sibyl-heartbeat-nhl", age_seconds=10.0)
        _create_heartbeat(tmp_path / "sibyl-heartbeat-mlb", age_seconds=400.0)
        _create_heartbeat(tmp_path / "sibyl-heartbeat-equities", age_seconds=15.0)
        _create_heartbeat(tmp_path / "sibyl-heartbeat-weather", age_seconds=200.0)
        n = check_heartbeats(
            glob_dir=tmp_path,
            glob_pattern="sibyl-heartbeat-*",
            staleness_s=120.0,
            alert_path=tmp_alert,
        )
        assert n == 2  # mlb + weather
        lines = tmp_alert.read_text().strip().splitlines()
        services = {json.loads(line)["details"]["service"] for line in lines}
        assert services == {"mlb", "weather"}

    def test_glob_pattern_filters_unrelated_files(self, tmp_path: Path, tmp_alert: Path) -> None:
        _create_heartbeat(tmp_path / "sibyl-heartbeat-nhl", age_seconds=300.0)
        _create_heartbeat(tmp_path / "other-file.txt", age_seconds=300.0)
        n = check_heartbeats(
            glob_dir=tmp_path,
            glob_pattern="sibyl-heartbeat-*",
            staleness_s=120.0,
            alert_path=tmp_alert,
        )
        assert n == 1
        line = tmp_alert.read_text().strip()
        entry = json.loads(line)
        assert entry["details"]["service"] == "nhl"
