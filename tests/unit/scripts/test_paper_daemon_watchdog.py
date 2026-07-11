"""Tests for the paper-daemon watchdog (2026-07-07 dark-daemon incident).

Contract: checks a HARDCODED expected list (a wrongly DISABLED unit must
alert — enabled-units introspection would miss exactly that), writes a
status JSON, webhooks on any not-active unit, always exits 0.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import paper_daemon_watchdog as wd  # noqa: E402


@pytest.fixture(autouse=True)
def _status_path(tmp_path, monkeypatch):
    p = tmp_path / "health.json"
    monkeypatch.setattr(wd, "STATUS_PATH", p)
    return p


def _proc(stdout: str) -> MagicMock:
    m = MagicMock()
    m.stdout = stdout
    return m


class TestWatchdog:
    def test_all_active_no_alert(self, _status_path, monkeypatch):
        monkeypatch.delenv("SIBYL_PAPER_WATCHDOG_UNITS", raising=False)
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("active\n")),
            patch.object(wd, "_notify") as notify,
        ):
            assert wd.main() == 0
            notify.assert_not_called()
        status = json.loads(_status_path.read_text())
        assert status["healthy"] is True
        assert set(status["expected"]) == set(wd.DEFAULT_UNITS)

    def test_inactive_unit_alerts_and_still_exits_zero(self, _status_path, monkeypatch):
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb,sibyl-paper-nhl")

        def run(cmd, **kwargs):
            unit = cmd[-1]
            return _proc("inactive\n" if unit == "sibyl-paper-mlb" else "active\n")

        with (
            patch.object(wd.subprocess, "run", side_effect=run),
            patch.object(wd, "_notify") as notify,
        ):
            assert wd.main() == 0  # fail-soft ALWAYS
            notify.assert_called_once_with({"sibyl-paper-mlb": "inactive"})
        status = json.loads(_status_path.read_text())
        assert status["healthy"] is False
        assert status["states"]["sibyl-paper-mlb"] == "inactive"

    def test_systemctl_failure_is_checkfailed_not_crash(self, _status_path, monkeypatch):
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb")
        with (
            patch.object(wd.subprocess, "run", side_effect=OSError("no systemctl")),
            patch.object(wd, "_notify") as notify,
        ):
            assert wd.main() == 0
            notify.assert_called_once_with({"sibyl-paper-mlb": "check-failed"})

    def test_env_list_overrides_defaults(self, monkeypatch):
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", " a , b ,")
        assert wd._expected_units() == ["a", "b"]

    def test_webhook_failure_swallowed(self, _status_path, monkeypatch):
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb")
        with patch.object(wd.subprocess, "run", return_value=_proc("failed\n")):
            # _notify's import of sibyl.monitoring.webhooks may fail in a
            # stripped env — main() must still exit 0.
            with patch.dict(sys.modules, {"sibyl.monitoring.webhooks": None}):
                assert wd.main() == 0


class TestFlapControl:
    """Panel round: alert on transition + hourly re-alert, not every tick;
    one recovery notification; disabled webhooks must be loud."""

    def test_no_realert_within_cooldown(self, _status_path, monkeypatch):
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb")
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("inactive\n")),
            patch.object(wd, "_notify", return_value=True) as notify,
        ):
            wd.main()  # first detection → alert
            wd.main()  # same failure 10 min later → suppressed
            assert notify.call_count == 1

    def test_changed_unhealthy_set_realerts(self, _status_path, monkeypatch):
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb,sibyl-paper-nhl")

        def run_first(cmd, **kw):
            return _proc("inactive\n" if cmd[-1] == "sibyl-paper-mlb" else "active\n")

        def run_second(cmd, **kw):
            return _proc("inactive\n")  # nhl joins the outage

        with patch.object(wd, "_notify", return_value=True) as notify:
            with patch.object(wd.subprocess, "run", side_effect=run_first):
                wd.main()
            with patch.object(wd.subprocess, "run", side_effect=run_second):
                wd.main()
            assert notify.call_count == 2  # transition → immediate re-alert

    def test_recovery_notifies_once(self, _status_path, monkeypatch):
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb")
        with patch.object(wd, "_notify", return_value=True):
            with patch.object(wd.subprocess, "run", return_value=_proc("inactive\n")):
                wd.main()
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("active\n")),
            patch.object(wd, "_notify_recovery") as rec,
        ):
            wd.main()
            wd.main()  # second healthy tick → no repeat
            rec.assert_called_once_with(["sibyl-paper-mlb"])

    def test_disabled_webhooks_logs_error_and_returns_false(self, monkeypatch, caplog):
        import logging as _logging

        class _Cfg:
            enabled = False

        class _Notifier:
            config = _Cfg()

        fake_mod = type(sys)("sibyl.monitoring.webhooks")
        fake_mod.WebhookNotifier = type(
            "WebhookNotifier", (), {"from_env": classmethod(lambda cls: _Notifier())}
        )
        with patch.dict(sys.modules, {"sibyl.monitoring.webhooks": fake_mod}):
            with caplog.at_level(_logging.ERROR, logger="paper_daemon_watchdog"):
                assert wd._notify({"sibyl-paper-mlb": "inactive"}) is False
        assert any("NO alert can be delivered" in r.message for r in caplog.records)
