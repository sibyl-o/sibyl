"""Tests for ``sibyl.monitoring.memory_pressure``."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.monitoring.memory_pressure import (
    STATE_GREEN,
    STATE_RED,
    STATE_UNKNOWN,
    STATE_YELLOW,
    MemoryPressureMonitor,
    ProbeSample,
    classify,
    parse_meminfo,
    parse_psi,
    read_probe,
)

# ---------------------------------------------------------------------- parsers


def test_parse_meminfo_strips_kB_suffix():
    text = "MemTotal:       16384000 kB\nMemAvailable:    8192000 kB\nFoo: bar\n"
    info = parse_meminfo(text)
    assert info["MemTotal"] == 16_384_000.0
    assert info["MemAvailable"] == 8_192_000.0
    assert "Foo" not in info  # unparseable values skipped


def test_parse_meminfo_handles_missing_kB():
    text = "MemTotal:       16384000\nMemAvailable:    8192000\n"
    info = parse_meminfo(text)
    assert info["MemTotal"] == 16_384_000.0


def test_parse_psi_extracts_some_line():
    text = (
        "some avg10=1.23 avg60=4.56 avg300=7.89 total=12345\n"
        "full avg10=0.11 avg60=0.22 avg300=0.33 total=67890\n"
    )
    avg10, avg60, avg300 = parse_psi(text)
    assert avg10 == 1.23
    assert avg60 == 4.56
    assert avg300 == 7.89


def test_parse_psi_missing_some_returns_zeros():
    avg10, avg60, avg300 = parse_psi("full avg10=1.0 avg60=2.0 avg300=3.0 total=0\n")
    assert (avg10, avg60, avg300) == (0.0, 0.0, 0.0)


# ---------------------------------------------------------------------- read_probe


def test_read_probe_with_temp_files(tmp_path):
    meminfo = tmp_path / "meminfo"
    psi = tmp_path / "pressure_memory"
    meminfo.write_text("MemTotal:       16384000 kB\nMemAvailable:    8192000 kB\n")
    psi.write_text(
        "some avg10=1.0 avg60=2.0 avg300=3.0 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n"
    )

    sample = read_probe(meminfo_path=meminfo, psi_path=psi)
    assert sample.ok
    assert sample.psi_available
    assert sample.mem_total_mib == pytest.approx(16_000.0, rel=0.01)
    assert sample.mem_available_mib == pytest.approx(8000.0, rel=0.01)
    assert sample.psi_some_avg60 == 2.0


def test_read_probe_missing_psi_still_ok(tmp_path):
    meminfo = tmp_path / "meminfo"
    psi = tmp_path / "nonexistent"
    meminfo.write_text("MemTotal: 16384000 kB\nMemAvailable: 8192000 kB\n")

    sample = read_probe(meminfo_path=meminfo, psi_path=psi)
    assert sample.ok
    assert not sample.psi_available
    assert sample.psi_some_avg60 == 0.0


def test_read_probe_missing_meminfo_fails(tmp_path):
    sample = read_probe(meminfo_path=tmp_path / "nope", psi_path=tmp_path / "also-no")
    assert not sample.ok
    assert "meminfo read" in sample.error


def test_read_probe_zero_memtotal_fails(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemAvailable:  100 kB\n")
    sample = read_probe(meminfo_path=meminfo, psi_path=tmp_path / "no-psi")
    assert not sample.ok
    assert "MemTotal" in sample.error


# ---------------------------------------------------------------------- classify


def _make_sample(mem_mib: float, psi60: float = 0.0, psi_available: bool = True) -> ProbeSample:
    return ProbeSample(
        ok=True,
        mem_available_mib=mem_mib,
        mem_total_mib=16384.0,
        psi_some_avg10=0.0,
        psi_some_avg60=psi60,
        psi_some_avg300=0.0,
        psi_available=psi_available,
    )


def _kw():
    return dict(
        yellow_mem_mib=1024.0,
        red_mem_mib=256.0,
        yellow_psi_avg60=30.0,
        red_psi_avg60=50.0,
    )


def test_classify_green():
    assert classify(_make_sample(8000.0, psi60=0.0), **_kw()) == STATE_GREEN


def test_classify_yellow_from_low_mem():
    assert classify(_make_sample(800.0, psi60=0.0), **_kw()) == STATE_YELLOW


def test_classify_yellow_from_psi():
    assert classify(_make_sample(8000.0, psi60=35.0), **_kw()) == STATE_YELLOW


def test_classify_red_from_critical_mem():
    assert classify(_make_sample(100.0, psi60=0.0), **_kw()) == STATE_RED


def test_classify_red_from_critical_psi():
    assert classify(_make_sample(8000.0, psi60=70.0), **_kw()) == STATE_RED


def test_classify_red_wins_over_yellow():
    """Low mem AND high PSI — RED should win."""
    assert classify(_make_sample(100.0, psi60=70.0), **_kw()) == STATE_RED


def test_classify_unknown_on_failed_sample():
    s = ProbeSample(ok=False, error="x")
    assert classify(s, **_kw()) == STATE_UNKNOWN


def test_classify_ignores_psi_when_unavailable():
    """High psi60 but psi_available=False (e.g. macOS) should be ignored."""
    assert classify(_make_sample(8000.0, psi60=99.0, psi_available=False), **_kw()) == STATE_GREEN


# ---------------------------------------------------------------------- monitor


def _build_monitor(tmp_path: Path, **overrides):
    state_path = tmp_path / "state.json"
    return MemoryPressureMonitor(
        probe_interval_s=0.01,
        state_path=str(state_path),
        meminfo_path=tmp_path / "meminfo",
        psi_path=tmp_path / "psi",
        transition_samples=3,
        notifier=MagicMock(),
        **overrides,
    )


def _write_meminfo(tmp_path: Path, total_kib: int, avail_kib: int) -> None:
    (tmp_path / "meminfo").write_text(f"MemTotal: {total_kib} kB\nMemAvailable: {avail_kib} kB\n")


def test_monitor_writes_state_file(tmp_path):
    monitor = _build_monitor(tmp_path)
    _write_meminfo(tmp_path, 16_384_000, 8_192_000)
    monitor.probe_once()
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["state"] == "green"
    assert state["probe_count"] == 1
    assert "thresholds" in state


def test_monitor_hysteresis_no_transition_on_single_yellow(tmp_path):
    monitor = _build_monitor(tmp_path)
    _write_meminfo(tmp_path, 16_384_000, 8_192_000)  # GREEN
    monitor.probe_once()
    assert monitor.status.state == "green"
    _write_meminfo(tmp_path, 16_384_000, 500_000)  # YELLOW candidate (≈ 488 MiB)
    monitor.probe_once()
    # Still GREEN — only 1 yellow sample, need 3.
    assert monitor.status.state == "green"
    assert monitor._candidate_state == "yellow"
    assert monitor._candidate_count == 1


def test_monitor_hysteresis_transitions_after_threshold_samples(tmp_path):
    monitor = _build_monitor(tmp_path)
    _write_meminfo(tmp_path, 16_384_000, 8_192_000)
    monitor.probe_once()  # green

    _write_meminfo(tmp_path, 16_384_000, 500_000)  # ≈ 488 MiB → yellow
    monitor.probe_once()
    monitor.probe_once()
    assert monitor.status.state == "green"
    monitor.probe_once()
    assert monitor.status.state == "yellow"

    # Webhook fired with severity=warning
    assert monitor._notifier.notify.call_count == 1
    call = monitor._notifier.notify.call_args
    assert call.kwargs["event_type"] == "memory_pressure"
    assert call.kwargs["severity"] == "warning"


def test_monitor_transitions_yellow_to_red(tmp_path):
    monitor = _build_monitor(tmp_path)
    _write_meminfo(tmp_path, 16_384_000, 500_000)
    for _ in range(3):
        monitor.probe_once()
    assert monitor.status.state == "yellow"
    monitor._notifier.reset_mock()

    _write_meminfo(tmp_path, 16_384_000, 100_000)  # ≈ 97 MiB → RED
    for _ in range(3):
        monitor.probe_once()
    assert monitor.status.state == "red"

    sev = monitor._notifier.notify.call_args.kwargs["severity"]
    assert sev == "critical"


def test_monitor_recovers_red_to_green(tmp_path):
    monitor = _build_monitor(tmp_path)
    _write_meminfo(tmp_path, 16_384_000, 100_000)  # RED
    for _ in range(3):
        monitor.probe_once()
    assert monitor.status.state == "red"

    monitor._notifier.reset_mock()
    _write_meminfo(tmp_path, 16_384_000, 8_192_000)  # back to GREEN
    for _ in range(3):
        monitor.probe_once()
    assert monitor.status.state == "green"

    sev = monitor._notifier.notify.call_args.kwargs["severity"]
    assert sev == "info"


def test_monitor_oscillating_doesnt_fire(tmp_path):
    """Alternating green/yellow each cycle resets candidate counter."""
    monitor = _build_monitor(tmp_path)
    for i in range(6):
        if i % 2 == 0:
            _write_meminfo(tmp_path, 16_384_000, 8_192_000)
        else:
            _write_meminfo(tmp_path, 16_384_000, 500_000)
        monitor.probe_once()
    assert monitor.status.state == "green"
    assert monitor._notifier.notify.call_count == 0


def test_read_state_file_missing(tmp_path):
    assert MemoryPressureMonitor.read_state_file(tmp_path / "nope") is None


def test_read_state_file_round_trip(tmp_path):
    state_path = tmp_path / "state.json"
    monitor = _build_monitor(tmp_path)
    _write_meminfo(tmp_path, 16_384_000, 8_192_000)
    monitor.probe_once()
    read_back = MemoryPressureMonitor.read_state_file(state_path)
    assert read_back is not None
    assert read_back["state"] == "green"


def test_from_env_reads_overrides(monkeypatch):
    monkeypatch.setenv("SIBYL_MEMORY_YELLOW_MIB", "2048")
    monkeypatch.setenv("SIBYL_MEMORY_RED_MIB", "512")
    monkeypatch.setenv("SIBYL_MEMORY_YELLOW_PSI", "25")
    monkeypatch.setenv("SIBYL_MEMORY_RED_PSI", "60")
    m = MemoryPressureMonitor.from_env()
    assert m.yellow_mem_mib == 2048.0
    assert m.red_mem_mib == 512.0
    assert m.yellow_psi_avg60 == 25.0
    assert m.red_psi_avg60 == 60.0


def test_notifier_failure_does_not_crash_probe(tmp_path):
    """A raising notifier must not prevent the next probe from running."""
    monitor = _build_monitor(tmp_path)
    monitor._notifier.notify.side_effect = RuntimeError("webhook down")

    _write_meminfo(tmp_path, 16_384_000, 500_000)
    for _ in range(3):
        monitor.probe_once()
    # State still transitioned even though notify raised
    assert monitor.status.state == "yellow"
    # Subsequent probes still work
    monitor.probe_once()
    assert monitor.status.probe_count == 4


def test_compose_alert_red_text():
    sample = _make_sample(50.0, psi60=80.0)
    msg, sev = MemoryPressureMonitor._compose_alert("yellow", "red", sample)
    assert sev == "critical"
    assert "RED" in msg
    assert "50" in msg or "50.0" in msg
