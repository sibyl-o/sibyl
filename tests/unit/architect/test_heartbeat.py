"""Tests for the architect heartbeat marker.

Covers the orchestrator-coordination contract: architect writes a fresh
heartbeat each tick; supervisor-watch reads it and no-ops while fresh.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.architect.heartbeat import (
    DEFAULT_STALE_AFTER_S,
    heartbeat_path,
    is_active,
    read_heartbeat,
    write_heartbeat,
)


class TestWrite:
    def test_writes_atomic_json(self, tmp_path: Path) -> None:
        write_heartbeat(tmp_path, tick=7, interval_s=300.0, pid=4242)
        path = heartbeat_path(tmp_path)
        assert path.is_file()
        payload = json.loads(path.read_text())
        assert payload["tick"] == 7
        assert payload["interval_s"] == 300.0
        assert payload["pid"] == 4242
        assert "ts" in payload

    def test_creates_parent_dir(self, tmp_path: Path) -> None:
        nested = tmp_path / "deep" / "data"
        write_heartbeat(nested, tick=1, interval_s=60.0)
        assert heartbeat_path(nested).is_file()

    def test_no_temp_left_behind(self, tmp_path: Path) -> None:
        write_heartbeat(tmp_path, tick=1, interval_s=60.0)
        leftovers = list(tmp_path.glob("*.tmp"))
        assert leftovers == []


class TestIsActive:
    def test_missing_file_is_inactive(self, tmp_path: Path) -> None:
        assert is_active(tmp_path) is False

    def test_corrupt_file_is_inactive(self, tmp_path: Path) -> None:
        heartbeat_path(tmp_path).write_text("{not json")
        assert is_active(tmp_path) is False

    def test_missing_ts_is_inactive(self, tmp_path: Path) -> None:
        heartbeat_path(tmp_path).write_text(json.dumps({"tick": 1}))
        assert is_active(tmp_path) is False

    def test_fresh_is_active(self, tmp_path: Path) -> None:
        write_heartbeat(tmp_path, tick=1, interval_s=60.0)
        assert is_active(tmp_path) is True

    def test_stale_is_inactive(self, tmp_path: Path) -> None:
        # Hand-craft an old timestamp.
        old = datetime.now(UTC) - timedelta(seconds=DEFAULT_STALE_AFTER_S * 2)
        heartbeat_path(tmp_path).write_text(
            json.dumps({"ts": old.isoformat(), "tick": 0, "interval_s": 60.0, "pid": 1})
        )
        assert is_active(tmp_path) is False

    def test_future_ts_is_inactive(self, tmp_path: Path) -> None:
        # Clock skew → don't trust a heartbeat from the future.
        future = datetime.now(UTC) + timedelta(seconds=120)
        heartbeat_path(tmp_path).write_text(
            json.dumps({"ts": future.isoformat(), "tick": 0, "interval_s": 60.0, "pid": 1})
        )
        assert is_active(tmp_path) is False

    def test_explicit_now_param(self, tmp_path: Path) -> None:
        ts = datetime(2026, 4, 26, 12, 0, 0, tzinfo=UTC)
        heartbeat_path(tmp_path).write_text(
            json.dumps({"ts": ts.isoformat(), "tick": 1, "interval_s": 60.0, "pid": 1})
        )
        assert is_active(tmp_path, now=ts + timedelta(seconds=30)) is True
        assert is_active(tmp_path, now=ts + timedelta(seconds=DEFAULT_STALE_AFTER_S + 1)) is False


class TestRead:
    def test_round_trip(self, tmp_path: Path) -> None:
        write_heartbeat(tmp_path, tick=3, interval_s=120.0, pid=99)
        hb = read_heartbeat(tmp_path)
        assert hb is not None
        assert hb["tick"] == 3
        assert hb["pid"] == 99

    def test_missing_returns_none(self, tmp_path: Path) -> None:
        assert read_heartbeat(tmp_path) is None
