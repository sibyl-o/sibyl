"""Actual diagnostic consumers: temporary snapshots, no live IPC or notifications."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.auditing.checks import runtime
from sibyl.monitoring.ops_dashboard import DashboardDataReader

ROOT = Path(__file__).resolve().parents[3]


def stamp(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


@pytest.mark.parametrize("kind", ["future", "naive", "number", "list", "malformed"])
def test_runtime_invalid_timestamp_warns(tmp_path, monkeypatch, kind):
    value = {
        "future": stamp(-3600),
        "naive": datetime.now().isoformat(),
        "number": 5,
        "list": [],
        "malformed": "bad",
    }[kind]
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps({"sibyl_last_seen": value}))
    monkeypatch.setenv("SIBYL_AUDIT_HEARTBEAT_PATH", str(path))
    result = runtime.check_ipc_heartbeat()
    assert result.ok is False
    assert result.severity == "warn"


@pytest.mark.parametrize("ttl", [0, -1, float("nan"), float("inf"), True, "bad"])
def test_runtime_invalid_ttl_warns(tmp_path, monkeypatch, ttl):
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps({"sibyl_last_seen": stamp(1)}))
    monkeypatch.setenv("SIBYL_AUDIT_HEARTBEAT_PATH", str(path))
    monkeypatch.setattr(
        runtime, "_load_audit_config", lambda: {"ipc": {"sibyl_last_seen_max_age_s": ttl}}
    )
    result = runtime.check_ipc_heartbeat()
    assert result.ok is False
    assert result.severity == "warn"


@pytest.mark.parametrize("stale_role", ["dx_last_seen", "sibyl_last_seen"])
def test_dashboard_recent_mtime_cannot_hide_stale_peer(tmp_path, stale_role):
    data = {"dx_last_seen": stamp(1), "sibyl_last_seen": stamp(1)}
    data[stale_role] = stamp(3600)
    (tmp_path / "heartbeat.json").write_text(json.dumps(data))
    result = DashboardDataReader(tmp_path, ipc_dir=tmp_path).read_ipc_status()
    entry = next(item for item in result["files"] if item["file"] == "heartbeat.json")
    assert entry["stale"] is True
    assert entry["peers"][stale_role]["state"] == "stale"
    assert entry["age_seconds"] >= 3600


@pytest.mark.parametrize("payload", ["[]", "{", "{}"])
def test_dashboard_bad_snapshot_is_not_fresh(tmp_path, payload):
    (tmp_path / "heartbeat.json").write_text(payload)
    result = DashboardDataReader(tmp_path, ipc_dir=tmp_path).read_ipc_status()
    entry = next(item for item in result["files"] if item["file"] == "heartbeat.json")
    assert entry["stale"] is True


def run_alert(tmp_path, value):
    heartbeat = tmp_path / "heartbeat.json"
    heartbeat.write_text(json.dumps({"sibyl_last_seen": value}))
    # Execute the actual script, redirecting only its filesystem paths and notifier.
    source = (ROOT / "scripts/sibyl_alert_ipc_stale.sh").read_text()
    source = source.replace("/tmp/sibyl-dx/heartbeat.json", str(heartbeat))
    source = source.replace("/tmp/sibyl-alert-ipc-stale.state", str(tmp_path / "alert.state"))
    notifier = tmp_path / "notify.sh"
    notifier.write_text('telegram_notify() { printf "stub notification\\n"; }\n')
    source = source.replace("/home/sibyl/sibyl/scripts/lib/telegram_notify.sh", str(notifier))
    # The tested checkout source accompanies a relocated script fixture.
    source = source.replace(
        '$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)', str(ROOT / "scripts")
    )
    script = tmp_path / "alert.sh"
    script.write_text(source)
    return subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=os.environ.copy()
    )


def test_actual_shell_rejects_future_timestamp(tmp_path):
    result = run_alert(tmp_path, stamp(-3600))
    assert result.returncode == 42, result.stderr
    assert "future" in result.stdout


@pytest.mark.parametrize("age", [0, 1, 59.999, 60, 60.001, -0.001, -3600])
@pytest.mark.parametrize("ttl", [60.0, 0, float("inf"), float("nan"), True])
def test_canonical_bridge_parity(tmp_path, monkeypatch, age, ttl):
    from sibyl.ipc import bridge
    from sibyl.monitoring.ipc_heartbeat import read_heartbeat_status

    fixed = datetime(2026, 9, 17, tzinfo=UTC)

    class Clock(datetime):
        @staticmethod
        def now(tz):
            return fixed

        fromisoformat = datetime.fromisoformat

    monkeypatch.setattr(bridge, "datetime", Clock)
    real_bridge = bridge.DXBridge(str(tmp_path))
    value = (fixed - timedelta(seconds=age)).isoformat()
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps({"dx_last_seen": value}))
    status = read_heartbeat_status(path, ttl, now=fixed)["peers"]["dx_last_seen"]
    assert (status["state"] == "fresh") is real_bridge.check_dx_alive(ttl)


@pytest.mark.parametrize("value", ["bad", "2026-09-17T00:00:00", None, 0, [], {}])
def test_bridge_invalid_snapshot_parity(tmp_path, value):
    from sibyl.ipc.bridge import DXBridge
    from sibyl.monitoring.ipc_heartbeat import read_heartbeat_status

    bridge = DXBridge(str(tmp_path))
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps({"dx_last_seen": value}))
    status = read_heartbeat_status(path, 60)["peers"]["dx_last_seen"]
    assert (status["state"] == "fresh") is bridge.check_dx_alive(60)


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory", "oversize"])
def test_unsafe_snapshot_refused_without_blocking(tmp_path, kind):
    from sibyl.monitoring.ipc_heartbeat import read_heartbeat_status

    path = tmp_path / "heartbeat.json"
    if kind == "symlink":
        target = tmp_path / "target"
        target.write_text(json.dumps({"dx_last_seen": stamp(1)}))
        path.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_text(" " * 65537)
    assert read_heartbeat_status(path, 60)["state"] == "invalid"


def test_probe_does_not_construct_bridge_or_mutate_files(tmp_path, monkeypatch):
    from sibyl.ipc.bridge import DXBridge
    from sibyl.monitoring.ipc_heartbeat import read_heartbeat_status

    def forbidden(*args, **kwargs):
        pytest.fail("diagnostics must never construct a writing/cleaning bridge")

    monkeypatch.setattr(DXBridge, "__init__", forbidden)
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps({"dx_last_seen": stamp(1)}))
    before = path.stat()
    payload = path.read_bytes()
    assert read_heartbeat_status(path, 60)["peers"]["dx_last_seen"]["state"] == "fresh"
    assert path.read_bytes() == payload
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert list(tmp_path.iterdir()) == [path]
    assert read_heartbeat_status(tmp_path / "absent" / "heartbeat.json", 60)["state"] == "missing"
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("role", ["dx_last_seen", "sibyl_last_seen"])
def test_dashboard_missing_peer_is_observation_not_new_owner_requirement(tmp_path, role):
    (tmp_path / "heartbeat.json").write_text(json.dumps({role: stamp(1)}))
    result = DashboardDataReader(tmp_path, ipc_dir=tmp_path).read_ipc_status()
    entry = next(item for item in result["files"] if item["file"] == "heartbeat.json")
    assert entry["stale"] is False
    assert entry["scope"] == "aggregate_roles"
    assert sorted(p["state"] for p in entry["peers"].values()) == ["fresh", "missing"]


def test_runtime_preserves_missing_offhost_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_AUDIT_HEARTBEAT_PATH", str(tmp_path / "missing.json"))
    result = runtime.check_ipc_heartbeat()
    assert result.ok is True
    assert result.severity == "info"
    assert result.actual == "missing file"


@pytest.mark.parametrize(("age", "exit_code"), [(1, 0), (300, 42)])
def test_actual_shell_fresh_and_stale(tmp_path, age, exit_code):
    result = run_alert(tmp_path, stamp(age))
    assert result.returncode == exit_code, result.stderr
    if exit_code == 0:
        assert result.stdout == ""
        assert not (tmp_path / "alert.state").exists()
    else:
        assert "stub notification" in result.stdout
        assert "stale" in result.stdout
        # Existing cooldown suppresses repeated notification but preserves detection.
        again = run_alert(tmp_path, stamp(age))
        assert again.returncode == 42
        assert again.stdout == ""


@pytest.mark.parametrize("value", ["20260917T000000.000000Z", "2026-09-16T20:00:00-04:00"])
def test_canonical_timestamp_formats(value):
    from sibyl.monitoring.ipc_heartbeat import peer_status

    observed = peer_status(value, 60, now=datetime(2026, 9, 17, 0, 0, 1, tzinfo=UTC))
    assert observed["state"] == "fresh"
    assert observed["age_seconds"] == 1
