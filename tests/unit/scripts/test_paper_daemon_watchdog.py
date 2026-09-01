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
        # This fixture reports EVERY unit active, retired ones included — so the
        # resurrection latch necessarily re-arms them and the expectation is the
        # full set. That is the latch demonstrating itself: a retired unit that is
        # running is watched again. The retirement filter proper is covered by
        # TestRetirementIsDeclaredNotImplied, and the not-running case (where the
        # retirement actually suppresses) by TestRetirementCannotHideARunningBook.
        assert set(status["expected"]) == set(wd.DEFAULT_UNITS)
        assert set(status["rearmed"]) == set(wd.RETIRED_UNITS)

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


class TestBothScopeProbe:
    """P0-4 reconciliation (2026-07-30): the repo ships some paper units
    system-scope while gmk runs user-scope twins — a single-scope probe reads
    a plain 'inactive' for a unit living in the OTHER scope (coverage-by-
    drift). A unit active in EITHER scope is healthy."""

    def test_system_scope_active_wins_over_user_inactive(self, _status_path, monkeypatch):
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb")

        def run(cmd, **kwargs):
            return _proc("inactive\n" if "--user" in cmd else "active\n")

        with (
            patch.object(wd.subprocess, "run", side_effect=run),
            patch.object(wd, "_notify") as notify,
        ):
            assert wd.main() == 0
            notify.assert_not_called()
        status = json.loads(_status_path.read_text())
        assert status["healthy"] is True

    def test_inactive_in_both_scopes_still_alerts(self, _status_path, monkeypatch):
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb")
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("inactive\n")),
            patch.object(wd, "_notify") as notify,
        ):
            assert wd.main() == 0
            notify.assert_called_once_with({"sibyl-paper-mlb": "inactive"})


class TestRecoveryRetry:
    """The recovery event is single-shot per transition and schedules the
    paired incident's close — a swallowed send orphaned id 3501 forever.
    Failures persist in pending_recovery and retry each healthy tick."""

    def test_failed_recovery_persists_and_retries(self, _status_path, monkeypatch):
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb")

        # Tick 1: unhealthy -> down-alert, state records the unhealthy set.
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("inactive\n")),
            patch.object(wd, "_notify", return_value=True),
        ):
            assert wd.main() == 0

        # Tick 2: healthy again, but the recovery send FAILS -> pending.
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("active\n")),
            patch.object(wd, "_notify_recovery", return_value=False) as rec1,
        ):
            assert wd.main() == 0
            rec1.assert_called_once_with(["sibyl-paper-mlb"])
        status = json.loads(_status_path.read_text())
        assert status["pending_recovery"] == ["sibyl-paper-mlb"]

        # Tick 3: still healthy, retry succeeds -> pending clears.
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("active\n")),
            patch.object(wd, "_notify_recovery", return_value=True) as rec2,
        ):
            assert wd.main() == 0
            rec2.assert_called_once_with(["sibyl-paper-mlb"])
        status = json.loads(_status_path.read_text())
        assert status["pending_recovery"] == []

    def test_refault_carries_pending_recovery_through(self, _status_path, monkeypatch):
        """A pending recovery must survive an unhealthy tick (panel review:
        clearing on re-fault re-created the orphan class for cross-set faults —
        an unrelated unit going down must not discard a still-valid recovery;
        even for the SAME unit the retried recovery is honest — it did recover,
        and the new fault opens/bumps its own row)."""
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb")
        # Healthy tick with a failed recovery -> pending survives...
        _status_path.write_text(
            json.dumps(
                {
                    "states": {"sibyl-paper-mlb": "inactive"},
                    "last_alert_at": None,
                }
            )
        )
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("active\n")),
            patch.object(wd, "_notify_recovery", return_value=False),
        ):
            assert wd.main() == 0
        assert json.loads(_status_path.read_text())["pending_recovery"] == ["sibyl-paper-mlb"]
        # ...and an unhealthy tick CARRIES it (retried next healthy tick).
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("inactive\n")),
            patch.object(wd, "_notify", return_value=True),
        ):
            assert wd.main() == 0
        assert json.loads(_status_path.read_text())["pending_recovery"] == ["sibyl-paper-mlb"]

    def test_user_scope_failed_is_never_masked_by_system_active(self, _status_path, monkeypatch):
        """Gemini panel fix: fall back to system scope ONLY when user scope is
        blind ("inactive" = unloaded). A user-scope "failed" unit EXISTS and is
        unhealthy — a same-named system-scope twin must not mask the crash."""
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-mlb")

        def run(cmd, **kwargs):
            return _proc("failed\n" if "--user" in cmd else "active\n")

        with (
            patch.object(wd.subprocess, "run", side_effect=run),
            patch.object(wd, "_notify", return_value=True) as notify,
        ):
            assert wd.main() == 0
            notify.assert_called_once_with({"sibyl-paper-mlb": "failed"})


class TestRetirementIsDeclaredNotImplied:
    """A retired book must leave the expectation; a disabled one must not.

    This watchdog deliberately checks a HARDCODED expected list rather than
    enabled-units, because a wrongly DISABLED unit is the exact failure it was
    built for (2026-07-07: `sibyl-paper-mlb` stopped mid-season, DISABLED not
    crashed, unnoticed for 4 days). So "skip units that are disabled" is not an
    available fix — it reopens that incident.

    What the list could not express was INTENT. When the crypto book was retired
    on 2026-08-29 its entry stayed behind, so the watchdog correctly complained
    every 10 minutes: 66 occurrences on one incident, still open. Alarming
    forever about an intentional state is how an operator learns to ignore the
    alarm class — and this is the class that had to be read in July.

    Retirement is therefore an explicit declaration carrying a reason, not a
    silent deletion from a tuple.
    """

    def test_a_retired_unit_is_not_expected(self, monkeypatch):
        import paper_daemon_watchdog as wd

        monkeypatch.delenv("SIBYL_PAPER_WATCHDOG_UNITS", raising=False)
        monkeypatch.setattr(wd, "RETIRED_UNITS", {"sibyl-paper-gone": "retired 2026-01-01: reason"})
        monkeypatch.setattr(wd, "DEFAULT_UNITS", ("sibyl-paper-live", "sibyl-paper-gone"))
        assert wd._expected_units() == ["sibyl-paper-live"]

    def test_every_retirement_carries_a_reason(self):
        """A bare name would be indistinguishable from an accidental deletion."""
        import paper_daemon_watchdog as wd

        for unit, reason in wd.RETIRED_UNITS.items():
            assert isinstance(reason, str) and len(reason.strip()) > 20, (
                f"{unit} retired without a real reason — a future reader cannot "
                "tell this from a mistake"
            )

    def test_a_unit_that_is_merely_DISABLED_still_alerts(self, monkeypatch):
        """The 2026-07-07 lesson, pinned. Disabled-but-expected must still fire —
        otherwise this fix would trade one silence for the original one."""
        import paper_daemon_watchdog as wd

        monkeypatch.delenv("SIBYL_PAPER_WATCHDOG_UNITS", raising=False)
        monkeypatch.setattr(wd, "RETIRED_UNITS", {})
        monkeypatch.setattr(wd, "DEFAULT_UNITS", ("sibyl-paper-mlb",))
        assert wd._expected_units() == ["sibyl-paper-mlb"]

    def test_an_explicit_env_list_still_wins_over_retirement(self, monkeypatch):
        """The operator can always re-arm a retired unit without a code change —
        otherwise resurrecting a book would need a deploy to become monitored."""
        import paper_daemon_watchdog as wd

        monkeypatch.setattr(wd, "RETIRED_UNITS", {"sibyl-paper-gone": "retired 2026-01-01: reason"})
        monkeypatch.setenv("SIBYL_PAPER_WATCHDOG_UNITS", "sibyl-paper-gone")
        assert wd._expected_units() == ["sibyl-paper-gone"]


class TestRetirementCannotHideARunningBook:
    """Retiring a unit must not create the MIRROR of the 2026-07-07 blind spot.

    The unit files are deliberately retained, so `systemctl enable --now
    sibyl-paper-crypto` produces a state the watchdog could not previously see: a
    paper book running but not expected. Before retirement that book's crash
    alarmed; after it, silence. That trades 66 noisy occurrences for one quiet gap
    of exactly the class this file was born from.

    The guard only ever ADDS a unit to the expectation, so it cannot regress the
    disabled-still-alerts rule: systemd state is used as positive evidence to
    re-arm, never as grounds to drop a unit.

    It LATCHES, and that is the load-bearing part. Re-arming from live state alone
    would evaporate at the very moment it matters — the book dies, is no longer
    active, is therefore no longer expected, and the crash goes unreported.
    """

    def test_a_retired_unit_seen_running_is_monitored_again(self, _status_path, monkeypatch):
        import paper_daemon_watchdog as wd

        monkeypatch.delenv("SIBYL_PAPER_WATCHDOG_UNITS", raising=False)
        monkeypatch.setattr(wd, "DEFAULT_UNITS", ("sibyl-paper-live", "sibyl-paper-gone"))
        monkeypatch.setattr(wd, "RETIRED_UNITS", {"sibyl-paper-gone": "retired 2026-01-01: reason"})
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("active\n")),
            patch.object(wd, "_notify"),
        ):
            assert wd.main() == 0
        status = json.loads(_status_path.read_text())
        assert "sibyl-paper-gone" in status["expected"]
        assert "sibyl-paper-gone" in status["rearmed"]

    def test_the_rearm_LATCHES_so_the_later_crash_still_alerts(self, _status_path, monkeypatch):
        """The whole point. Without the latch, re-arming vanishes exactly when the
        unit dies — which is the only moment the alarm was for."""
        import paper_daemon_watchdog as wd

        monkeypatch.delenv("SIBYL_PAPER_WATCHDOG_UNITS", raising=False)
        monkeypatch.setattr(wd, "DEFAULT_UNITS", ("sibyl-paper-live", "sibyl-paper-gone"))
        monkeypatch.setattr(wd, "RETIRED_UNITS", {"sibyl-paper-gone": "retired 2026-01-01: reason"})
        _status_path.write_text(
            json.dumps({"rearmed": ["sibyl-paper-gone"], "states": {}, "healthy": True})
        )
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("inactive\n")),
            patch.object(wd, "_notify") as notify,
        ):
            assert wd.main() == 0
            notify.assert_called_once()
            assert "sibyl-paper-gone" in notify.call_args[0][0]

    def test_a_retired_unit_that_is_NOT_running_stays_silent(self, _status_path, monkeypatch):
        """The noise this PR exists to stop must actually stop."""
        import paper_daemon_watchdog as wd

        monkeypatch.delenv("SIBYL_PAPER_WATCHDOG_UNITS", raising=False)
        monkeypatch.setattr(wd, "DEFAULT_UNITS", ("sibyl-paper-live", "sibyl-paper-gone"))
        monkeypatch.setattr(wd, "RETIRED_UNITS", {"sibyl-paper-gone": "retired 2026-01-01: reason"})
        with (
            patch.object(wd.subprocess, "run", return_value=_proc("inactive\n")),
            patch.object(wd, "_notify") as notify,
        ):
            assert wd.main() == 0
            assert "sibyl-paper-gone" not in notify.call_args[0][0]


class TestTheRetirementRecordIsChecked:
    """The record IS the deliverable, so check the mistakes actually made.

    A length floor was the first attempt and it pins a proxy: "retired per chat"
    passes at 17 characters over the bar while carrying no provenance. Worse, a
    typo'd key ("sibyl-paper-cyrpto") satisfies every length rule while retiring
    nothing at all — the alarm keeps firing and every test stays green.
    """

    def test_a_retirement_names_a_unit_that_is_actually_expected(self):
        import paper_daemon_watchdog as wd

        unknown = set(wd.RETIRED_UNITS) - set(wd.DEFAULT_UNITS)
        assert not unknown, (
            f"{unknown} retired but not in DEFAULT_UNITS — a typo here retires "
            "nothing and the alarm keeps firing"
        )

    def test_every_retirement_records_when(self):
        import re

        import paper_daemon_watchdog as wd

        for unit, reason in wd.RETIRED_UNITS.items():
            assert re.search(r"\b\d{4}-\d{2}-\d{2}\b", reason), (
                f"{unit}: retirement reason must carry a date — a future reader "
                f"needs to know WHEN this was decided; got {reason!r}"
            )
