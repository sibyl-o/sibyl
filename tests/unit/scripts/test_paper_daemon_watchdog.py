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
