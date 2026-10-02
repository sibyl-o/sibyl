"""The captured venue-rules check runs daily, on its own, and does not page yet (#2397).

``sibyl-venue-rules-captured`` runs the ``venue_rules_captured`` probe under the generic
pager with ``--no-alert``: a baseline week before it may page (tau, 2026-10-01). A broken
run still fails the unit (exit 1). These tests pin the wiring. Parse-only; they never
start a unit.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT_DIR = REPO_ROOT / "deploy" / "systemd-user"
SERVICE = UNIT_DIR / "sibyl-venue-rules-captured.service"
TIMER = UNIT_DIR / "sibyl-venue-rules-captured.timer"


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


def test_the_service_runs_the_captured_probe_under_the_pager_without_paging():
    # The baseline: --no-alert. Arming it is deleting that flag, and this test with it.
    (exec_start,) = _values(SERVICE, "Service", "ExecStart")
    assert exec_start == (
        "/home/sibyl/sibyl/.venv/bin/python /home/sibyl/sibyl/scripts/doctor_probe_alert.py "
        "--probe venue_rules_captured --no-alert"
    )
    assert _values(SERVICE, "Service", "Type") == ["oneshot"]


def test_the_probe_it_names_is_registered():
    from sibyl.doctor import get_probe

    assert get_probe("venue_rules_captured").name == "venue_rules_captured"


def test_a_detection_is_success_and_a_breakage_is_not():
    # 42 = found; 1 (broken: an ERROR, a crash, a skip) must fail the unit, --no-alert or not.
    assert _values(SERVICE, "Service", "SuccessExitStatus") == ["0 42"]


def test_the_service_reads_the_shared_env_file_only():
    assert _values(SERVICE, "Service", "EnvironmentFile") == ["/etc/sibyl/env"]
    assert _values(SERVICE, "Service", "WorkingDirectory") == ["/home/sibyl/sibyl"]


def test_the_service_is_started_only_by_its_timer():
    # sync_user_units enables a service that carries WantedBy=default.target; this one
    # must run only when its timer fires.
    assert "Install" not in _sections(SERVICE)


def test_the_timeout_covers_the_probes_statement_timeout():
    from sibyl.doctor.probes import venue_rules as vr

    (timeout,) = _values(SERVICE, "Service", "TimeoutStartSec")
    assert int(timeout) >= vr._CAPTURED_STATEMENT_TIMEOUT_MS / 1000 + 60


def test_the_memory_cap_and_the_zombie_guard_are_pinned():
    assert _values(SERVICE, "Service", "MemoryMax") == ["512M"]
    (guard,) = _values(SERVICE, "Service", "ExecStartPre")
    assert '"$$PWD" = /home/sibyl/sibyl' in guard and "exit 1" in guard


def test_the_timer_is_covered_by_the_zone_check():
    import json
    import sys

    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import check_timer_timezones as ctz

    deploy = REPO_ROOT / "deploy"
    assert TIMER in ctz.timer_files(deploy)
    missing, contradicting = ctz.scan(deploy)
    assert "sibyl-venue-rules-captured" not in json.dumps([missing, contradicting], default=str)


def test_the_timer_fires_daily_after_the_network_check_in_an_explicit_zone():
    assert _values(TIMER, "Timer", "OnCalendar") == ["*-*-* 06:10:00 America/New_York"]
    assert _values(TIMER, "Timer", "Persistent") == ["true"]
    assert _values(TIMER, "Timer", "Unit") == ["sibyl-venue-rules-captured.service"]
    assert _values(TIMER, "Install", "WantedBy") == ["timers.target"]


def test_the_journal_identity_and_the_hardening_are_pinned():
    # The baseline week is read from this unit's journal, by its identifier.
    assert _values(SERVICE, "Service", "SyslogIdentifier") == ["sibyl-venue-rules-captured"]
    assert _values(SERVICE, "Service", "NoNewPrivileges") == ["yes"]
    assert _values(TIMER, "Timer", "RandomizedDelaySec") == ["120"]
