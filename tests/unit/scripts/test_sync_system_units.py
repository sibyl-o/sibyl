"""Tests for scripts/sync_system_units.sh — the system-scope unit installer.

Behavioral contract for the NEW-service enable hint (OPS #1735 / #1754):

A newly-installed *daemonized* service (its own ``[Install]`` section, no
sibling ``.timer``) must print an ``enable --now`` hint so the operator starts
it. Before this, ``sibyl-dx-paper-earnings-straddle.service`` and its siblings
installed silently, the operator never started them, and they self-ticketed
every digest cycle as enabled-but-never-started.

The hint must NOT fire for the units that legitimately sit idle:
  * a timer-driven oneshot (entered via its timer — hinted separately),
  * a static manual oneshot (no ``[Install]`` — must never be "enabled").

A boot/standalone oneshot (``[Install]``, no timer, ``Type=oneshot``) is hinted
with a plain ``enable`` (no ``--now`` — don't auto-run a oneshot).

The script is exercised hermetically via SYNC_SYSTEM_UNITS_SRC/DST env
overrides so it needs neither root nor the host's systemd. Assertions key on
the ``sudo systemctl enable`` *hint command* lines (which appear only in the
hint blocks), never on the bare unit name — the script also logs an
``installed <name> (NEW)`` line for every copy, so a bare-name check would be
ambiguous.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "sync_system_units.sh"

_DAEMON = """\
[Unit]
Description=fake daemon

[Service]
Type=simple
ExecStart=/bin/true

[Install]
WantedBy=default.target
"""

_TIMER_ONESHOT_SVC = """\
[Unit]
Description=fake timer-driven oneshot

[Service]
Type=oneshot
ExecStart=/bin/true
"""

_TIMER = """\
[Unit]
Description=fake timer

[Timer]
OnCalendar=daily

[Install]
WantedBy=timers.target
"""

_MANUAL_ONESHOT = """\
[Unit]
Description=fake static manual oneshot

[Service]
Type=oneshot
ExecStart=/bin/true
"""

_BOOT_ONESHOT = """\
[Unit]
Description=fake boot oneshot

[Service]
Type=oneshot
ExecStart=/bin/true

[Install]
WantedBy=multi-user.target
"""


def _run(src: Path, dst: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["SYNC_SYSTEM_UNITS_SRC"] = str(src)
    env["SYNC_SYSTEM_UNITS_DST"] = str(dst)
    return subprocess.run(
        ["/bin/bash", str(_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )


def _enable_now(svc: str) -> str:
    return f"sudo systemctl enable --now {svc}"


def _enable_plain(svc: str) -> str:
    return f"sudo systemctl enable {svc}"


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    return src, dst


def _assert_not_hinted(stderr: str, svc: str) -> None:
    """Neither the daemon nor the oneshot hint form names this service."""
    assert _enable_now(svc) not in stderr
    assert _enable_plain(svc) not in stderr


class TestNewServiceEnableHint:
    def test_daemon_gets_enable_now_hint(self, dirs: tuple[Path, Path]):
        src, dst = dirs
        (src / "sibyl-fake-daemon.service").write_text(_DAEMON)
        result = _run(src, dst)
        assert result.returncode == 0
        assert _enable_now("sibyl-fake-daemon.service") in result.stderr
        # ...and the unit was actually installed.
        assert (dst / "sibyl-fake-daemon.service").is_file()

    def test_timer_driven_oneshot_not_hinted_as_service(self, dirs: tuple[Path, Path]):
        src, dst = dirs
        (src / "sibyl-fake-timed.service").write_text(_TIMER_ONESHOT_SVC)
        (src / "sibyl-fake-timed.timer").write_text(_TIMER)
        result = _run(src, dst)
        assert result.returncode == 0
        # The .service must not be hinted (its timer is the entry point)...
        _assert_not_hinted(result.stderr, "sibyl-fake-timed.service")
        # ...but the timer IS hinted (pre-existing behaviour, unbroken).
        assert _enable_now("sibyl-fake-timed.timer") in result.stderr

    def test_static_manual_oneshot_not_hinted(self, dirs: tuple[Path, Path]):
        src, dst = dirs
        (src / "sibyl-fake-manual.service").write_text(_MANUAL_ONESHOT)
        result = _run(src, dst)
        assert result.returncode == 0
        # No [Install] -> must never be told to "enable" it.
        _assert_not_hinted(result.stderr, "sibyl-fake-manual.service")
        # Installed, just not hinted.
        assert (dst / "sibyl-fake-manual.service").is_file()

    def test_boot_oneshot_hinted_without_now(self, dirs: tuple[Path, Path]):
        src, dst = dirs
        (src / "sibyl-fake-boot.service").write_text(_BOOT_ONESHOT)
        result = _run(src, dst)
        assert result.returncode == 0
        # Oneshot: enable for boot, but do NOT auto-run with --now.
        assert _enable_plain("sibyl-fake-boot.service") in result.stderr
        assert _enable_now("sibyl-fake-boot.service") not in result.stderr

    def test_already_installed_service_not_rehinted(self, dirs: tuple[Path, Path]):
        """Idempotent: a service already present (unchanged) emits no hint."""
        src, dst = dirs
        (src / "sibyl-fake-daemon.service").write_text(_DAEMON)
        (dst / "sibyl-fake-daemon.service").write_text(_DAEMON)  # pre-installed, identical
        result = _run(src, dst)
        assert result.returncode == 0
        _assert_not_hinted(result.stderr, "sibyl-fake-daemon.service")

    def test_mixed_set_hints_only_the_installable_units(self, dirs: tuple[Path, Path]):
        """End-to-end: the four shapes together produce exactly the right hints."""
        src, dst = dirs
        (src / "sibyl-fake-daemon.service").write_text(_DAEMON)
        (src / "sibyl-fake-timed.service").write_text(_TIMER_ONESHOT_SVC)
        (src / "sibyl-fake-timed.timer").write_text(_TIMER)
        (src / "sibyl-fake-manual.service").write_text(_MANUAL_ONESHOT)
        (src / "sibyl-fake-boot.service").write_text(_BOOT_ONESHOT)
        result = _run(src, dst)
        assert result.returncode == 0
        assert _enable_now("sibyl-fake-daemon.service") in result.stderr
        assert _enable_plain("sibyl-fake-boot.service") in result.stderr
        _assert_not_hinted(result.stderr, "sibyl-fake-timed.service")
        _assert_not_hinted(result.stderr, "sibyl-fake-manual.service")
