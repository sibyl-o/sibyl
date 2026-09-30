"""The venue-rules check must RUN daily and its finding must reach a human (weather v4 R4).

The doctor digest cannot carry it: it pages no one, and its worst-of exit code lets a
broken probe mask a CRITICAL. So ``sibyl-venue-rules`` runs the one probe under the generic
pager (``scripts/doctor_probe_alert.py``). These tests pin the wiring. Parse-only; they
never start a unit.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT_DIR = REPO_ROOT / "deploy" / "systemd-user"
SERVICE = UNIT_DIR / "sibyl-venue-rules.service"
TIMER = UNIT_DIR / "sibyl-venue-rules.timer"


def _sections(path: Path) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    current = None
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            out.setdefault(current, [])
        elif "=" in line and current is not None:
            k, v = line.split("=", 1)
            out[current].append((k.strip(), v.strip()))
    return out


def _values(path: Path, section: str, key: str) -> list[str]:
    return [v for k, v in _sections(path).get(section, []) if k == key]


def test_the_service_runs_the_pager_on_the_venue_rules_probe():
    (exec_start,) = _values(SERVICE, "Service", "ExecStart")
    assert exec_start == (
        "/home/sibyl/sibyl/.venv/bin/python /home/sibyl/sibyl/scripts/doctor_probe_alert.py "
        "--probe venue_rules"
    )
    assert _values(SERVICE, "Service", "Type") == ["oneshot"]


def test_a_detection_is_success_and_a_breakage_is_not():
    # 42 = found and paged; 1 (broken) must fail the unit.
    assert _values(SERVICE, "Service", "SuccessExitStatus") == ["0 42"]


def test_the_service_reads_the_shared_env_file_only():
    assert _values(SERVICE, "Service", "EnvironmentFile") == ["/etc/sibyl/env"]
    assert _values(SERVICE, "Service", "WorkingDirectory") == ["/home/sibyl/sibyl"]


def test_the_service_is_started_only_by_its_timer():
    assert "Install" not in _sections(SERVICE)


def test_the_timer_fires_daily_at_a_quiet_hour_in_an_explicit_zone():
    assert _values(TIMER, "Timer", "OnCalendar") == ["*-*-* 05:40:00 America/New_York"]
    assert _values(TIMER, "Timer", "Persistent") == ["true"]
    assert _values(TIMER, "Timer", "Unit") == ["sibyl-venue-rules.service"]
    assert _values(TIMER, "Install", "WantedBy") == ["timers.target"]
