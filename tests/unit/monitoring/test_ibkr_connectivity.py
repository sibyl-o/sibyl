"""Tests for IbkrConnectivityMonitor — staged probe + hysteresis alerting."""

from __future__ import annotations

import asyncio
import json
import socket
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.monitoring.ibkr_connectivity import (
    DEFAULT_PROBE_INTERVAL_S,
    STATE_GREEN,
    STATE_RED,
    STATE_YELLOW,
    ConnectivityStatus,
    IbkrConnectivityMonitor,
    ProbeResult,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _free_port() -> int:
    """Pick a free local TCP port for the duration of a test."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _start_dummy_listener(port: int) -> asyncio.AbstractServer:
    """Spin up a real listening socket so TCP-stage probes succeed."""

    async def handle(_reader, writer):  # pragma: no cover - just keep socket open
        writer.close()

    return await asyncio.start_server(handle, "127.0.0.1", port)


def _patch_ib_async(monkeypatch, *, accounts: list[str], should_fail: bool = False):
    """Replace ``ib_async.IB`` with an async-friendly mock."""
    fake_ib_module = MagicMock()
    instance = MagicMock()
    if should_fail:
        instance.connectAsync = AsyncMock(side_effect=ConnectionRefusedError("nope"))
    else:
        instance.connectAsync = AsyncMock(return_value=None)
    instance.managedAccounts = MagicMock(return_value=accounts)
    instance.disconnect = MagicMock()
    fake_ib_module.IB = MagicMock(return_value=instance)
    monkeypatch.setitem(__import__("sys").modules, "ib_async", fake_ib_module)
    return instance


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


def test_probe_result_defaults() -> None:
    r = ProbeResult(ok=True, stage="ok")
    assert r.ok is True
    assert r.managed_accounts == []
    assert r.elapsed_ms == 0.0


def test_connectivity_status_to_dict_roundtrips() -> None:
    s = ConnectivityStatus(state=STATE_GREEN, host="127.0.0.1", port=4002)
    d = s.to_dict()
    assert d["state"] == STATE_GREEN
    assert d["host"] == "127.0.0.1"
    assert d["port"] == 4002
    assert json.loads(json.dumps(d)) == d


# ---------------------------------------------------------------------------
# probe_once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.enable_socket  # tests use 127.0.0.1 — opts out of --disable-socket
async def test_probe_tcp_unreachable_marks_tcp_stage(tmp_path) -> None:
    monitor = IbkrConnectivityMonitor(
        host="127.0.0.1",
        port=_free_port(),  # nothing listening
        tcp_timeout_s=0.5,
        state_path=str(tmp_path / "state.json"),
    )
    result = await monitor.probe_once()
    assert result.ok is False
    assert result.stage == "tcp"
    assert result.elapsed_ms > 0


@pytest.mark.asyncio
@pytest.mark.enable_socket
async def test_probe_tcp_ok_then_ib_async_failure(tmp_path, monkeypatch) -> None:
    port = _free_port()
    server = await _start_dummy_listener(port)
    try:
        _patch_ib_async(monkeypatch, accounts=[], should_fail=True)
        monitor = IbkrConnectivityMonitor(
            host="127.0.0.1",
            port=port,
            tcp_timeout_s=0.5,
            handshake_timeout_s=1.0,
            state_path=str(tmp_path / "state.json"),
        )
        result = await monitor.probe_once()
        assert result.ok is False
        assert result.stage == "handshake"
        assert "ConnectionRefusedError" in result.error
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.enable_socket
async def test_probe_full_success(tmp_path, monkeypatch) -> None:
    port = _free_port()
    server = await _start_dummy_listener(port)
    try:
        _patch_ib_async(monkeypatch, accounts=["DUQ819212"])
        monitor = IbkrConnectivityMonitor(
            host="127.0.0.1",
            port=port,
            tcp_timeout_s=0.5,
            handshake_timeout_s=1.0,
            state_path=str(tmp_path / "state.json"),
        )
        result = await monitor.probe_once()
        assert result.ok is True
        assert result.stage == "ok"
        assert result.managed_accounts == ["DUQ819212"]
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.enable_socket
async def test_probe_handshake_ok_but_no_accounts(tmp_path, monkeypatch) -> None:
    """A logged-out gateway returns empty managedAccounts — must alert."""
    port = _free_port()
    server = await _start_dummy_listener(port)
    try:
        _patch_ib_async(monkeypatch, accounts=[])
        monitor = IbkrConnectivityMonitor(
            host="127.0.0.1",
            port=port,
            tcp_timeout_s=0.5,
            handshake_timeout_s=1.0,
            state_path=str(tmp_path / "state.json"),
        )
        result = await monitor.probe_once()
        assert result.ok is False
        assert result.stage == "accounts"
    finally:
        server.close()
        await server.wait_closed()


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def _apply(monitor: IbkrConnectivityMonitor, *results: ProbeResult) -> None:
    for r in results:
        monitor._update_status(r)  # type: ignore[attr-defined]


def test_state_stays_green_below_warning_threshold(tmp_path) -> None:
    m = IbkrConnectivityMonitor(warning_threshold=3, state_path=str(tmp_path / "s.json"))
    _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    assert m.status.state == STATE_GREEN  # 2 < 3
    assert m.status.consecutive_failures == 2


def test_state_transitions_to_yellow(tmp_path) -> None:
    m = IbkrConnectivityMonitor(
        warning_threshold=3,
        critical_threshold=10,
        state_path=str(tmp_path / "s.json"),
    )
    for _ in range(3):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    assert m.status.state == STATE_YELLOW


def test_state_transitions_to_red(tmp_path) -> None:
    m = IbkrConnectivityMonitor(
        warning_threshold=3,
        critical_threshold=10,
        state_path=str(tmp_path / "s.json"),
    )
    for _ in range(10):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    assert m.status.state == STATE_RED
    assert m.status.consecutive_failures == 10


def test_recovery_resets_to_green(tmp_path) -> None:
    m = IbkrConnectivityMonitor(warning_threshold=3, state_path=str(tmp_path / "s.json"))
    for _ in range(5):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    assert m.status.state == STATE_YELLOW
    _apply(m, ProbeResult(ok=True, stage="ok", managed_accounts=["DUQ"]))
    assert m.status.state == STATE_GREEN
    assert m.status.consecutive_failures == 0
    assert m.status.consecutive_successes == 1
    assert m.status.managed_accounts == ["DUQ"]
    assert m.status.last_error == ""


# ---------------------------------------------------------------------------
# Alerting (transition-only, no storms)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_alert_fires_only_on_state_transitions(tmp_path) -> None:
    notifier = MagicMock()
    notifier.notify = AsyncMock(return_value=True)
    m = IbkrConnectivityMonitor(
        warning_threshold=3,
        critical_threshold=10,
        state_path=str(tmp_path / "s.json"),
        notifier=notifier,
    )

    # 2 failures: still green, no alert
    for _ in range(2):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
        await m._maybe_alert(  # type: ignore[attr-defined]
            ProbeResult(ok=False, stage="tcp", error="boom")
        )
    assert notifier.notify.call_count == 0

    # 3rd failure: green → yellow, exactly one alert
    _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    await m._maybe_alert(  # type: ignore[attr-defined]
        ProbeResult(ok=False, stage="tcp", error="boom")
    )
    assert notifier.notify.call_count == 1
    args = notifier.notify.call_args
    assert args.kwargs["event_type"] == "broker_connectivity"
    assert args.kwargs["severity"] == "warning"

    # More yellow probes: no new alerts (still in yellow)
    for _ in range(5):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
        await m._maybe_alert(  # type: ignore[attr-defined]
            ProbeResult(ok=False, stage="tcp", error="boom")
        )
    assert notifier.notify.call_count == 1

    # Cross critical_threshold → second alert at critical severity
    for _ in range(2):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
        await m._maybe_alert(  # type: ignore[attr-defined]
            ProbeResult(ok=False, stage="tcp", error="boom")
        )
    assert notifier.notify.call_count == 2
    assert notifier.notify.call_args.kwargs["severity"] == "critical"

    # Recovery → third alert at info severity
    _apply(m, ProbeResult(ok=True, stage="ok", managed_accounts=["DUQ"]))
    await m._maybe_alert(  # type: ignore[attr-defined]
        ProbeResult(ok=True, stage="ok", managed_accounts=["DUQ"])
    )
    assert notifier.notify.call_count == 3
    assert notifier.notify.call_args.kwargs["severity"] == "info"


@pytest.mark.asyncio
async def test_state_transition_emits_grep_friendly_journald_line(tmp_path, caplog) -> None:
    """Audit R-P1-4: every state transition logs the stage that caused it
    in a grep-friendly format (`probe=<state> stage=<tcp|...>`). Without
    this, journalctl on a stale-red probe shows only the startup line +
    webhook delivery warnings; investigators have to read the JSON state
    file to learn the failing stage.
    """
    import logging

    notifier = MagicMock()
    notifier.notify = AsyncMock(return_value=True)
    m = IbkrConnectivityMonitor(
        warning_threshold=2,
        critical_threshold=10,
        state_path=str(tmp_path / "s.json"),
        notifier=notifier,
    )

    with caplog.at_level(logging.WARNING, logger="sibyl.monitoring.ibkr_connectivity"):
        # Force the green→yellow transition with a TCP-stage failure.
        for _ in range(2):
            _apply(m, ProbeResult(ok=False, stage="tcp", error="connection refused"))
        await m._maybe_alert(  # type: ignore[attr-defined]
            ProbeResult(ok=False, stage="tcp", error="connection refused")
        )

    transition_lines = [
        r.getMessage() for r in caplog.records if "state transition" in r.getMessage()
    ]
    assert len(transition_lines) == 1
    line = transition_lines[0]
    # Exact tag prefixes — operator's grep targets these substrings
    assert "probe=yellow" in line
    assert "stage=tcp" in line
    assert "consecutive_failures=2" in line


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------


def test_write_state_atomic(tmp_path) -> None:
    state_path = tmp_path / "state.json"
    m = IbkrConnectivityMonitor(state_path=str(state_path))
    _apply(m, ProbeResult(ok=True, stage="ok", managed_accounts=["DUQ"]))
    m._write_state()  # type: ignore[attr-defined]
    snap = json.loads(state_path.read_text())
    assert snap["state"] == STATE_GREEN
    assert snap["managed_accounts"] == ["DUQ"]


def test_read_state_file_missing_returns_none(tmp_path) -> None:
    assert IbkrConnectivityMonitor.read_state_file(tmp_path / "nonexistent.json") is None


def test_read_state_file_corrupt_returns_none(tmp_path) -> None:
    p = tmp_path / "bad.json"
    p.write_text("{ not valid json")
    assert IbkrConnectivityMonitor.read_state_file(p) is None


def test_read_state_file_roundtrip(tmp_path) -> None:
    state_path = tmp_path / "state.json"
    m = IbkrConnectivityMonitor(state_path=str(state_path))
    _apply(m, ProbeResult(ok=True, stage="ok", managed_accounts=["X1"]))
    m._write_state()  # type: ignore[attr-defined]
    snap = IbkrConnectivityMonitor.read_state_file(state_path)
    assert snap is not None
    assert snap["managed_accounts"] == ["X1"]


# ---------------------------------------------------------------------------
# Env factory
# ---------------------------------------------------------------------------


def test_from_env_paper_default(monkeypatch) -> None:
    monkeypatch.delenv("IBKR_HOST", raising=False)
    monkeypatch.delenv("IBKR_PORT", raising=False)
    monkeypatch.delenv("IBKR_PAPER", raising=False)
    m = IbkrConnectivityMonitor.from_env()
    assert m.host == "127.0.0.1"
    assert m.port == 4002  # paper default
    assert m.probe_interval_s == DEFAULT_PROBE_INTERVAL_S


def test_from_env_live_when_paper_false(monkeypatch) -> None:
    monkeypatch.setenv("IBKR_PAPER", "false")
    monkeypatch.delenv("IBKR_PORT", raising=False)
    m = IbkrConnectivityMonitor.from_env()
    assert m.port == 4001


def test_from_env_explicit_port_wins(monkeypatch) -> None:
    monkeypatch.setenv("IBKR_PAPER", "true")
    monkeypatch.setenv("IBKR_PORT", "9999")
    m = IbkrConnectivityMonitor.from_env()
    assert m.port == 9999


# ---------------------------------------------------------------------------
# PM #9 — auto-restart wiring on RED transition (stage=tcp only)
# ---------------------------------------------------------------------------


class _FakeProc:
    """Minimal asyncio.subprocess.Process stand-in for systemctl mocking."""

    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b""):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


@pytest.mark.asyncio
async def test_auto_restart_disabled_by_default(tmp_path, monkeypatch) -> None:
    """Operator must opt in — RED transition without flag is a no-op."""
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return _FakeProc()

    monkeypatch.setattr(
        "sibyl.monitoring.ibkr_connectivity.asyncio.create_subprocess_exec",
        fake_exec,
    )
    notifier = MagicMock()
    notifier.notify = AsyncMock(return_value=True)
    m = IbkrConnectivityMonitor(
        warning_threshold=1,
        critical_threshold=2,
        state_path=str(tmp_path / "s.json"),
        notifier=notifier,
        # auto_restart_enabled defaults to False
    )
    # Cross threshold to RED
    for _ in range(2):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    await m._maybe_alert(  # type: ignore[attr-defined]
        ProbeResult(ok=False, stage="tcp", error="boom")
    )
    assert calls == [], "auto-restart fired despite default-off"


@pytest.mark.asyncio
async def test_auto_restart_fires_on_red_transition_tcp_stage(tmp_path, monkeypatch) -> None:
    """RED transition + opt-in + tcp-stage → systemctl restart fires once."""
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return _FakeProc(returncode=0, stdout=b"")

    monkeypatch.setattr(
        "sibyl.monitoring.ibkr_connectivity.asyncio.create_subprocess_exec",
        fake_exec,
    )
    notifier = MagicMock()
    notifier.notify = AsyncMock(return_value=True)
    m = IbkrConnectivityMonitor(
        warning_threshold=1,
        critical_threshold=2,
        state_path=str(tmp_path / "s.json"),
        notifier=notifier,
        auto_restart_enabled=True,
        auto_restart_unit="ibgateway.service",
    )
    for _ in range(2):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    await m._maybe_alert(  # type: ignore[attr-defined]
        ProbeResult(ok=False, stage="tcp", error="boom")
    )
    assert len(calls) == 1
    assert calls[0] == ("systemctl", "--user", "restart", "ibgateway.service")


@pytest.mark.asyncio
async def test_auto_restart_skipped_when_stage_is_handshake(tmp_path, monkeypatch) -> None:
    """handshake-stage failure means gateway is up but auth/IB API is broken
    — restarting the gateway won't fix that. Auto-restart must skip."""
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return _FakeProc()

    monkeypatch.setattr(
        "sibyl.monitoring.ibkr_connectivity.asyncio.create_subprocess_exec",
        fake_exec,
    )
    notifier = MagicMock()
    notifier.notify = AsyncMock(return_value=True)
    m = IbkrConnectivityMonitor(
        warning_threshold=1,
        critical_threshold=2,
        state_path=str(tmp_path / "s.json"),
        notifier=notifier,
        auto_restart_enabled=True,
    )
    for _ in range(2):
        _apply(m, ProbeResult(ok=False, stage="handshake", error="auth"))
    await m._maybe_alert(  # type: ignore[attr-defined]
        ProbeResult(ok=False, stage="handshake", error="auth")
    )
    assert calls == []


@pytest.mark.asyncio
async def test_auto_restart_cooldown_blocks_second_attempt(tmp_path, monkeypatch) -> None:
    """Within the cooldown window, a second RED transition must NOT restart."""
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return _FakeProc()

    monkeypatch.setattr(
        "sibyl.monitoring.ibkr_connectivity.asyncio.create_subprocess_exec",
        fake_exec,
    )
    notifier = MagicMock()
    notifier.notify = AsyncMock(return_value=True)
    m = IbkrConnectivityMonitor(
        warning_threshold=1,
        critical_threshold=2,
        state_path=str(tmp_path / "s.json"),
        notifier=notifier,
        auto_restart_enabled=True,
        auto_restart_cooldown_s=300.0,
    )
    # First RED transition → fires
    for _ in range(2):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    await m._maybe_alert(  # type: ignore[attr-defined]
        ProbeResult(ok=False, stage="tcp", error="boom")
    )
    assert len(calls) == 1
    # Recovery + new RED transition (within cooldown) → must NOT fire again
    _apply(m, ProbeResult(ok=True, stage="ok", managed_accounts=["DUQ"]))
    await m._maybe_alert(  # type: ignore[attr-defined]
        ProbeResult(ok=True, stage="ok", managed_accounts=["DUQ"])
    )
    for _ in range(2):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    await m._maybe_alert(  # type: ignore[attr-defined]
        ProbeResult(ok=False, stage="tcp", error="boom")
    )
    assert len(calls) == 1, "auto-restart fired inside cooldown window"


@pytest.mark.asyncio
async def test_auto_restart_subprocess_failure_does_not_crash_monitor(
    tmp_path, monkeypatch, caplog
) -> None:
    """A FileNotFoundError (no systemctl on host) or OSError must be absorbed
    — the monitor must keep running so the next probe still drives state."""
    import logging

    async def fake_exec(*args, **kwargs):
        raise FileNotFoundError("systemctl not on PATH")

    monkeypatch.setattr(
        "sibyl.monitoring.ibkr_connectivity.asyncio.create_subprocess_exec",
        fake_exec,
    )
    notifier = MagicMock()
    notifier.notify = AsyncMock(return_value=True)
    m = IbkrConnectivityMonitor(
        warning_threshold=1,
        critical_threshold=2,
        state_path=str(tmp_path / "s.json"),
        notifier=notifier,
        auto_restart_enabled=True,
    )
    for _ in range(2):
        _apply(m, ProbeResult(ok=False, stage="tcp", error="boom"))
    with caplog.at_level(logging.WARNING, logger="sibyl.monitoring.ibkr_connectivity"):
        # Must NOT raise.
        await m._maybe_alert(  # type: ignore[attr-defined]
            ProbeResult(ok=False, stage="tcp", error="boom")
        )
    assert any("auto-restart subprocess failed" in r.message for r in caplog.records)


def test_from_env_auto_restart_off_by_default(monkeypatch) -> None:
    """Without IBKR_AUTO_RESTART set, the constructed monitor has auto-restart
    disabled — protects an operator who hasn't explicitly opted in."""
    monkeypatch.delenv("IBKR_AUTO_RESTART", raising=False)
    m = IbkrConnectivityMonitor.from_env()
    assert m.auto_restart_enabled is False


def test_from_env_auto_restart_truthy_strings_enable(monkeypatch) -> None:
    for val in ("1", "true", "True", "yes", "YES"):
        monkeypatch.setenv("IBKR_AUTO_RESTART", val)
        m = IbkrConnectivityMonitor.from_env()
        assert m.auto_restart_enabled is True, f"value {val!r} should enable"
