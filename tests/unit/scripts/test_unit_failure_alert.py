"""Unit tests for scripts/unit_failure_alert.py.

Fixture-driven: a fake command runner feeds canned ``systemctl status``
output and an injected notify spy captures the alert, so no systemd (or
network) is needed. Covers: alert fires with the unit name + journal tail
in details, bare (%N, suffixless) instance names, scope selection (--user
vs system-first-then-user fallback), the per-unit cooldown (fires+stamps /
suppressed within window / fires after expiry / failed delivery retries),
unconfigured-notifier loud logging with exit 0, malformed/empty status
output still alerting, and never-raises/exit-0 resilience.
"""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "unit_failure_alert.py"

spec = importlib.util.spec_from_file_location("unit_failure_alert", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["unit_failure_alert"] = mod
spec.loader.exec_module(mod)


@pytest.fixture(autouse=True)
def _isolated_cooldown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the module's default cooldown dir at a per-test tmp dir so a
    stamp written by one test can never suppress an alert in another."""
    monkeypatch.setattr(mod, "COOLDOWN_DIR", tmp_path / "cooldown")


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

SYSTEM_STATUS = (
    "x sibyl-borg-backup.service - Sibyl borgbackup snapshot\n"
    "     Loaded: loaded (/etc/systemd/system/sibyl-borg-backup.service; enabled)\n"
    "     Active: failed (Result: exit-code) since Wed 2026-07-15 03:00:12 UTC\n"
    "    Process: 4242 ExecStart=/bin/bash scripts/borg_backup.sh (code=exited, status=2)\n"
    "\n"
    "Jul 15 03:00:10 gmk borg[4242]: Repository ... lock timeout\n"
    "Jul 15 03:00:12 gmk systemd[1]: sibyl-borg-backup.service: Failed with result 'exit-code'.\n"
)

USER_STATUS = (
    "x sibyl-paper-watchdog.service - Sibyl paper-daemon watchdog\n"
    "     Active: failed (Result: exit-code) since Wed 2026-07-15 04:00:00 UTC\n"
    "Jul 15 04:00:00 gmk python[777]: Traceback (most recent call last):\n"
)


def make_run_cmd(
    *,
    system: Any = None,
    user: Any = None,
):
    """Fake run_cmd dispatching on --user; entries are CmdResult or str stdout."""

    def to_result(entry: Any) -> Any:
        if entry is None:
            return mod.CmdResult(4, "", "Unit not found.")
        if isinstance(entry, str):
            return mod.CmdResult(3, entry)  # failed unit → status rc=3 + output
        return entry

    calls: list[list[str]] = []

    def run(cmd: list[str]) -> Any:
        calls.append(list(cmd))
        return to_result(user if "--user" in cmd else system)

    run.calls = calls
    return run


class NotifySpy:
    """Capture notify(message, details, severity) calls; scripted results."""

    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls: list[tuple[str, dict, str]] = []

    def __call__(self, message: str, details: dict, severity: str) -> bool:
        self.calls.append((message, details, severity))
        return self.result


# ---------------------------------------------------------------------------
# Alert content
# ---------------------------------------------------------------------------


def test_alert_fires_with_unit_name_and_journal_tail() -> None:
    spy = NotifySpy()
    rc = mod.run_once(
        "sibyl-borg-backup.service",
        run_cmd=make_run_cmd(system=SYSTEM_STATUS),
        notify=spy,
    )
    assert rc == 0
    assert len(spy.calls) == 1
    message, details, severity = spy.calls[0]
    assert message == "UNIT FAILED: sibyl-borg-backup.service"
    assert severity == "critical"
    assert details["unit"] == "sibyl-borg-backup.service"
    assert details["scope"] == "system"
    # The journal tail rides along inside the status text.
    assert "lock timeout" in details["status"]
    assert "Failed with result 'exit-code'" in details["status"]


def test_status_command_shape() -> None:
    run_cmd = make_run_cmd(system=SYSTEM_STATUS)
    mod.run_once("sibyl-x.service", run_cmd=run_cmd, notify=NotifySpy())
    assert run_cmd.calls[0] == [
        "systemctl",
        "status",
        "sibyl-x.service",
        "-n",
        str(mod.JOURNAL_LINES),
        "--no-pager",
    ]


def test_bare_name_instance_passed_through_and_alerts() -> None:
    """OnFailure=sibyl-alert@%N.service delivers a SUFFIXLESS instance name —
    it must flow to systemctl verbatim (systemctl appends .service itself)
    and appear bare in the alert."""
    spy = NotifySpy()
    run_cmd = make_run_cmd(system=SYSTEM_STATUS)
    rc = mod.run_once("sibyl-borg-backup", run_cmd=run_cmd, notify=spy)
    assert rc == 0
    assert run_cmd.calls[0] == [
        "systemctl",
        "status",
        "sibyl-borg-backup",
        "-n",
        str(mod.JOURNAL_LINES),
        "--no-pager",
    ]
    message, details, _ = spy.calls[0]
    assert message == "UNIT FAILED: sibyl-borg-backup"
    assert details["unit"] == "sibyl-borg-backup"


def test_oversized_status_is_truncated() -> None:
    spy = NotifySpy()
    mod.run_once(
        "sibyl-x.service",
        run_cmd=make_run_cmd(system="x" * (mod.MAX_DETAIL_CHARS * 2)),
        notify=spy,
    )
    assert len(spy.calls[0][1]["status"]) == mod.MAX_DETAIL_CHARS


# ---------------------------------------------------------------------------
# Scope selection
# ---------------------------------------------------------------------------


def test_user_flag_queries_user_scope_only() -> None:
    spy = NotifySpy()
    run_cmd = make_run_cmd(system=SYSTEM_STATUS, user=USER_STATUS)
    mod.run_once("sibyl-paper-watchdog.service", user=True, run_cmd=run_cmd, notify=spy)
    assert all("--user" in call for call in run_cmd.calls)
    _, details, _ = spy.calls[0]
    assert details["scope"] == "user"
    assert "Traceback" in details["status"]


def test_system_first_falls_back_to_user_on_unknown_unit() -> None:
    spy = NotifySpy()
    # Unit unknown at system scope (rc=4) → user scope answers.
    run_cmd = make_run_cmd(system=None, user=USER_STATUS)
    mod.run_once("sibyl-paper-watchdog.service", run_cmd=run_cmd, notify=spy)
    assert ["--user" in call for call in run_cmd.calls] == [False, True]
    _, details, _ = spy.calls[0]
    assert details["scope"] == "user"
    assert "Traceback" in details["status"]


def test_system_answer_skips_user_probe() -> None:
    run_cmd = make_run_cmd(system=SYSTEM_STATUS, user=USER_STATUS)
    mod.run_once("sibyl-borg-backup.service", run_cmd=run_cmd, notify=NotifySpy())
    assert len(run_cmd.calls) == 1
    assert "--user" not in run_cmd.calls[0]


# ---------------------------------------------------------------------------
# Per-unit cooldown
# ---------------------------------------------------------------------------


def test_first_alert_fires_and_stamps_cooldown(tmp_path: Path) -> None:
    spy = NotifySpy()
    cooldown_dir = tmp_path / "cd"
    mod.run_once(
        "sibyl-borg-backup",
        run_cmd=make_run_cmd(system=SYSTEM_STATUS),
        notify=spy,
        cooldown_dir=cooldown_dir,
    )
    assert len(spy.calls) == 1
    assert (cooldown_dir / "sibyl-borg-backup").is_file()


def test_second_alert_within_cooldown_suppressed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    spy = NotifySpy()
    cooldown_dir = tmp_path / "cd"
    run_cmd = make_run_cmd(system=SYSTEM_STATUS)
    mod.run_once("sibyl-borg-backup", run_cmd=run_cmd, notify=spy, cooldown_dir=cooldown_dir)
    with caplog.at_level("INFO", logger="unit_failure_alert"):
        rc = mod.run_once(
            "sibyl-borg-backup", run_cmd=run_cmd, notify=spy, cooldown_dir=cooldown_dir
        )
    assert rc == 0
    assert len(spy.calls) == 1  # second alert suppressed
    assert any(
        "alert_suppressed: sibyl-borg-backup (cooldown)" in r.message for r in caplog.records
    )


def test_alert_fires_again_after_cooldown_expiry(tmp_path: Path) -> None:
    spy = NotifySpy()
    cooldown_dir = tmp_path / "cd"
    run_cmd = make_run_cmd(system=SYSTEM_STATUS)
    mod.run_once("sibyl-borg-backup", run_cmd=run_cmd, notify=spy, cooldown_dir=cooldown_dir)
    # Pretend the next failure arrives after the window has fully elapsed.
    later = time.time() + mod.COOLDOWN_SECONDS + 1
    mod.run_once(
        "sibyl-borg-backup", run_cmd=run_cmd, notify=spy, cooldown_dir=cooldown_dir, now=later
    )
    assert len(spy.calls) == 2


def test_failed_delivery_does_not_stamp_so_next_failure_retries(tmp_path: Path) -> None:
    spy = NotifySpy(result=False)
    cooldown_dir = tmp_path / "cd"
    run_cmd = make_run_cmd(system=SYSTEM_STATUS)
    mod.run_once("sibyl-borg-backup", run_cmd=run_cmd, notify=spy, cooldown_dir=cooldown_dir)
    assert not (cooldown_dir / "sibyl-borg-backup").exists()  # no stamp on failure
    mod.run_once("sibyl-borg-backup", run_cmd=run_cmd, notify=spy, cooldown_dir=cooldown_dir)
    assert len(spy.calls) == 2  # retried, not suppressed


def test_cooldown_filename_sanitized(tmp_path: Path) -> None:
    """A path-hostile unit name must not escape the cooldown dir."""
    spy = NotifySpy()
    cooldown_dir = tmp_path / "cd"
    mod.run_once(
        "../evil/unit name",
        run_cmd=make_run_cmd(system=SYSTEM_STATUS),
        notify=spy,
        cooldown_dir=cooldown_dir,
    )
    stamps = list(cooldown_dir.iterdir())
    assert len(stamps) == 1
    assert stamps[0].parent == cooldown_dir
    assert "/" not in stamps[0].name


# ---------------------------------------------------------------------------
# Malformed / empty output still alerts
# ---------------------------------------------------------------------------


def test_malformed_status_output_still_alerts() -> None:
    spy = NotifySpy()
    mod.run_once(
        "sibyl-x.service",
        run_cmd=make_run_cmd(system="garbage \x00 not systemctl output"),
        notify=spy,
    )
    assert len(spy.calls) == 1
    assert spy.calls[0][1]["status"].startswith("garbage")


def test_empty_output_both_scopes_still_alerts_with_stderr() -> None:
    spy = NotifySpy()
    run_cmd = make_run_cmd(
        system=mod.CmdResult(4, "", "Unit sibyl-x.service could not be found."),
        user=mod.CmdResult(1, "", "Failed to connect to bus: No medium found"),
    )
    mod.run_once("sibyl-x.service", run_cmd=run_cmd, notify=spy)
    assert len(spy.calls) == 1
    _, details, severity = spy.calls[0]
    assert severity == "critical"
    assert details["status"]  # whatever it got — the stderr text


# ---------------------------------------------------------------------------
# Never raises / exit 0 always
# ---------------------------------------------------------------------------


def test_exploding_run_cmd_never_raises_and_exits_zero() -> None:
    def boom(cmd: list[str]) -> Any:
        raise RuntimeError("kaboom")

    assert mod.run_once("sibyl-x.service", run_cmd=boom, notify=NotifySpy()) == 0


def test_exploding_notify_never_raises_and_exits_zero() -> None:
    def bad_notify(message: str, details: dict, severity: str) -> bool:
        raise RuntimeError("notifier exploded")

    rc = mod.run_once(
        "sibyl-x.service", run_cmd=make_run_cmd(system=SYSTEM_STATUS), notify=bad_notify
    )
    assert rc == 0


def test_undelivered_alert_logs_error_but_exits_zero(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("ERROR", logger="unit_failure_alert"):
        rc = mod.run_once(
            "sibyl-x.service",
            run_cmd=make_run_cmd(system=SYSTEM_STATUS),
            notify=NotifySpy(result=False),
        )
    assert rc == 0
    assert any("NOT delivered" in rec.message for rec in caplog.records)


def test_main_bad_args_exit_zero() -> None:
    # argparse would sys.exit(2) — the wrapper must swallow it.
    assert mod.main([]) == 0
    assert mod.main(["--bogus-flag"]) == 0


def test_main_happy_path_uses_default_notify(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_run_once(unit: str, *, user: bool = False, **kwargs: Any) -> int:
        seen["unit"] = unit
        seen["user"] = user
        return 0

    monkeypatch.setattr(mod, "run_once", fake_run_once)
    assert mod.main(["--user", "sibyl-paper-watchdog.service"]) == 0
    assert seen == {"unit": "sibyl-paper-watchdog.service", "user": True}


# ---------------------------------------------------------------------------
# _default_notify — unconfigured notifier is LOUD, not silent
# ---------------------------------------------------------------------------


def test_default_notify_unconfigured_logs_loudly_and_returns_false(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for var in ("SIBYL_WEBHOOK_URLS", "SLACK_WEBHOOK_URL", "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    with caplog.at_level("ERROR", logger="unit_failure_alert"):
        delivered = mod._default_notify("UNIT FAILED: sibyl-x.service", {"unit": "x"}, "critical")
    assert delivered is False
    assert any("CANNOT be delivered" in rec.message for rec in caplog.records)


def test_default_notify_never_raises_on_import_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    real_import = builtins.__import__

    def broken_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("sibyl"):
            raise ImportError("no sibyl on this host")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", broken_import)
    assert mod._default_notify("msg", {}, "critical") is False
