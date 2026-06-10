"""Tests for `/api/broker/ibkr/status` — down_duration_s computation.

Dashboard audit 2026-06-09 finding 51: the broker panel showed a raw
``consecutive_failures`` counter (e.g. "fails: 3964") forcing the
operator to multiply by the probe interval to estimate downtime. The
endpoint now derives ``down_duration_s = now - last_success_at``
whenever the (post-staleness-override) state is not ``green`` and the
probe has succeeded at least once; ``None`` otherwise so the frontend
falls back to the plain fails counter.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    (tmp_path / "data" / "research").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app

    app = create_app(project_root)
    return TestClient(app)


def _write_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    **overrides,
) -> Path:
    """Write a connectivity-probe state file and point the endpoint at it."""
    now = datetime.now(UTC)
    snap = {
        "state": "green",
        "host": "127.0.0.1",
        "port": 4002,
        "consecutive_failures": 0,
        "last_probe_at": now.isoformat(),
        "last_success_at": now.isoformat(),
        "last_error": None,
        "managed_accounts": ["DUQ819212"],
    }
    snap.update(overrides)
    state_path = tmp_path / "ibkr-connectivity.json"
    state_path.write_text(json.dumps(snap))
    monkeypatch.setenv("IBKR_MONITOR_STATE_PATH", str(state_path))
    return state_path


def test_red_state_gets_down_duration(client, tmp_path, monkeypatch) -> None:
    three_days = datetime.now(UTC) - timedelta(days=3)
    _write_state(
        tmp_path,
        monkeypatch,
        state="red",
        consecutive_failures=3964,
        last_success_at=three_days.isoformat(),
    )
    body = client.get("/api/broker/ibkr/status").json()
    assert body["state"] == "red"
    assert body["down_duration_s"] == pytest.approx(3 * 86400, abs=60)
    assert body["consecutive_failures"] == 3964


def test_green_state_has_none_down_duration(client, tmp_path, monkeypatch) -> None:
    _write_state(tmp_path, monkeypatch)
    body = client.get("/api/broker/ibkr/status").json()
    assert body["state"] == "green"
    assert body["down_duration_s"] is None


def test_never_succeeded_has_none_down_duration(client, tmp_path, monkeypatch) -> None:
    _write_state(
        tmp_path,
        monkeypatch,
        state="red",
        consecutive_failures=12,
        last_success_at=None,
    )
    body = client.get("/api/broker/ibkr/status").json()
    assert body["state"] == "red"
    assert body["down_duration_s"] is None


def test_stale_override_also_gets_down_duration(client, tmp_path, monkeypatch) -> None:
    """A green-on-disk snapshot whose probe is stale is also 'not green'.

    The override runs BEFORE the down-duration computation on purpose: a
    dead probe service means the broker state is unknown-at-best, and the
    operator still wants "how long since we last knew it was up".
    """
    old = datetime.now(UTC) - timedelta(hours=2)
    _write_state(
        tmp_path,
        monkeypatch,
        state="green",
        last_probe_at=old.isoformat(),
        last_success_at=old.isoformat(),
    )
    body = client.get("/api/broker/ibkr/status").json()
    assert body["state"] == "stale"
    assert body["down_duration_s"] == pytest.approx(2 * 3600, abs=60)


def test_malformed_last_success_at_is_safe(client, tmp_path, monkeypatch) -> None:
    _write_state(
        tmp_path,
        monkeypatch,
        state="yellow",
        consecutive_failures=4,
        last_success_at="not-a-timestamp",
    )
    body = client.get("/api/broker/ibkr/status").json()
    assert body["state"] == "yellow"
    assert body["down_duration_s"] is None


def test_missing_state_file_unchanged(client, monkeypatch, tmp_path) -> None:
    """The state_file_missing early return has no down_duration_s key —
    the frontend treats absent the same as null (falls back to fails)."""
    monkeypatch.setenv("IBKR_MONITOR_STATE_PATH", str(tmp_path / "nope.json"))
    body = client.get("/api/broker/ibkr/status").json()
    assert body["state"] == "unknown"
    assert "down_duration_s" not in body
