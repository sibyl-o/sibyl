"""Real file-lock, thread and Python/OCaml heartbeat regressions; temp IPC only."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.ipc.bridge import DXBridge


@pytest.fixture
def bridge(tmp_path):
    return DXBridge(base_dir=str(tmp_path / "ipc"))


@pytest.mark.parametrize("stamp", ["2099-01-01T00:00:00Z", "bad", "2026-09-17T12:00:00", 42])
def test_reader_refuses_invalid_or_future_stamp(bridge, stamp):
    (bridge.base_dir / "heartbeat.json").write_text(json.dumps({"dx_last_seen": stamp}))
    assert bridge.check_dx_alive() is False


@pytest.mark.parametrize("threshold", [0, -1, float("nan"), float("inf"), True, "bad"])
def test_reader_refuses_invalid_threshold(bridge, threshold):
    (bridge.base_dir / "heartbeat.json").write_text(
        json.dumps({"dx_last_seen": datetime.now(UTC).isoformat()})
    )
    assert bridge.check_dx_alive(max_age_s=threshold) is False


@pytest.mark.parametrize("payload", ["broken", "[]", '{"dx_last_seen":42}'])
def test_writer_refuses_corrupt_existing_without_erasing(bridge, payload):
    path = bridge.base_dir / "heartbeat.json"
    path.write_text(payload)
    with pytest.raises((ValueError, TypeError)):
        bridge.write_heartbeat()
    assert path.read_text() == payload
    assert bridge.check_dx_alive() is False


def test_partner_and_correlation_preserved(bridge):
    path = bridge.base_dir / "heartbeat.json"
    original = {"dx_last_seen": "2026-09-17T11:22:33Z", "correlation_id": "trace-1"}
    path.write_text(json.dumps(original))
    bridge.write_heartbeat()
    written = json.loads(path.read_text())
    assert written.items() >= original.items()
    assert written["sibyl_last_seen"]


def test_lock_timeout_never_writes_and_cleanup_preserves_lock(bridge):
    lock = bridge.base_dir / ".heartbeat.lock"
    with lock.open("a+") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        before = time.monotonic()
        with pytest.raises(TimeoutError):
            bridge.write_heartbeat()
        assert time.monotonic() - before < 2
        assert not (bridge.base_dir / "heartbeat.json").exists()
        inode = lock.stat().st_ino
        os.utime(lock, (0, 0))
        bridge.cleanup_stale(max_age_s=1)
        assert lock.stat().st_ino == inode
    bridge.write_heartbeat()
    assert lock.stat().st_ino == inode


def test_independent_bridge_threads_serialize_whole_transaction(bridge, monkeypatch):
    second = DXBridge(base_dir=str(bridge.base_dir))
    first_inside, release, second_inside = (threading.Event() for _ in range(3))
    original_first, original_second = bridge._atomic_write, second._atomic_write

    def first_write(*args):
        first_inside.set()
        assert release.wait(2)
        original_first(*args)

    def second_write(*args):
        second_inside.set()
        original_second(*args)

    monkeypatch.setattr(bridge, "_atomic_write", first_write)
    monkeypatch.setattr(second, "_atomic_write", second_write)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(bridge.write_heartbeat)
        assert first_inside.wait(2)
        latter = pool.submit(second.write_heartbeat)
        try:
            assert not second_inside.wait(0.05)
        finally:
            release.set()
        first.result(2)
        latter.result(2)
    assert second_inside.is_set()


# This child pauses inside the REAL Python publication while owning its lock.
# The second writer below executes the REAL OCaml Bridge.write_heartbeat.
PYTHON_HOLDER = """
import sys
from sibyl.ipc.bridge import DXBridge
bridge = DXBridge(base_dir=sys.argv[1])
original = bridge._atomic_write
def pause(*args):
    print("LOCKED", flush=True)
    sys.stdin.readline()
    original(*args)
bridge._atomic_write = pause
bridge.write_heartbeat()
"""


def ocaml_probe():
    root = Path(__file__).resolve().parents[3]
    path = root / "ocaml/_build/default/test/test_ipc_bridge.exe"
    if not path.exists():
        pytest.skip("build actual OCaml test_ipc_bridge executable for cross-language proof")
    return path


@pytest.mark.parametrize("crash", [False, True, "timeout"])
def test_real_python_writer_blocks_ocaml_then_release_preserves_peer(bridge, crash):
    probe = ocaml_probe()
    path = bridge.base_dir / "heartbeat.json"
    old = {"sibyl_last_seen": "2026-09-17T00:00:00Z", "correlation_id": "keep"}
    path.write_text(json.dumps(old))
    holder = subprocess.Popen(
        [sys.executable, "-c", PYTHON_HOLDER, str(bridge.base_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    writer = None
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        writer = subprocess.Popen(
            [str(probe), "heartbeat-write", str(bridge.base_dir)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert writer.stdout.readline().strip() == "ATTEMPT"
        time.sleep(0.05)
        assert writer.poll() is None, "OCaml bypassed Python's held native flock"
        assert json.loads(path.read_text()) == old
        if crash == "timeout":
            out, err = writer.communicate(timeout=3)
            assert writer.returncode == 1 and "250ms" in err, (out, err)
            assert json.loads(path.read_text()) == old
            holder.stdin.write("release\n")
            holder.stdin.flush()
            holder.wait(timeout=3)
            writer = subprocess.Popen(
                [str(probe), "heartbeat-write", str(bridge.base_dir)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        elif crash:
            holder.kill()
        else:
            holder.stdin.write("release\n")
            holder.stdin.flush()
        holder.wait(timeout=3)
        out, err = writer.communicate(timeout=3)
        assert writer.returncode == 0, (out, err)
        final = json.loads(path.read_text())
        assert final["dx_last_seen"]
        assert final["correlation_id"] == "keep"
        if crash is True:
            assert final["sibyl_last_seen"] == old["sibyl_last_seen"]
        else:
            assert final["sibyl_last_seen"] != old["sibyl_last_seen"]
    finally:
        for process in (holder, writer):
            if process is not None and process.poll() is None:
                process.kill()
            if process is not None:
                process.wait(timeout=3)


@pytest.mark.parametrize("kind", ["directory", "symlink", "fifo"])
def test_nonregular_heartbeat_refused_without_blocking(bridge, kind):
    path = bridge.base_dir / "heartbeat.json"
    if kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        target = bridge.base_dir / "other.json"
        target.write_text('{"dx_last_seen":null}')
        path.symlink_to(target)
    else:
        os.mkfifo(path)
    with pytest.raises(ValueError):
        bridge.write_heartbeat()
    assert bridge.check_dx_alive() is False


def test_exception_releases_lock_and_lock_symlink_refused(bridge, monkeypatch):
    original = bridge._atomic_write

    def fail(*args):
        raise OSError("injected write failure")

    monkeypatch.setattr(bridge, "_atomic_write", fail)
    with pytest.raises(OSError, match="injected"):
        bridge.write_heartbeat()
    monkeypatch.setattr(bridge, "_atomic_write", original)
    bridge.write_heartbeat()
    lock = bridge.base_dir / ".heartbeat.lock"
    lock.unlink()  # Test fixture only: production cleanup must never do this.
    target = bridge.base_dir / "unrelated.lock"
    target.write_text("untouched")
    lock.symlink_to(target)
    with pytest.raises(OSError):
        bridge.write_heartbeat()
    assert target.read_text() == "untouched"


def test_unrepresentable_threshold_is_not_alive(bridge):
    (bridge.base_dir / "heartbeat.json").write_text(
        json.dumps({"dx_last_seen": datetime.now(UTC).isoformat()})
    )
    assert bridge.check_dx_alive(max_age_s=10**1000) is False
