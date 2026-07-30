"""Tests for the promotion → serving try-restart hook (P0-4b).

Contract: a registry tier flip must SCHEDULE propagation instead of waiting for
an incidental restart (paper daemons resolve `@production` / `@paper_active`
once at startup). Every failure mode must be inert — the registry flip is the
durable decision and a restart problem must never undo or wedge it.
"""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock

from sibyl.autopilot.serving_restart import SERVING_UNITS, try_restart_serving


def _ok(returncode: int = 0) -> MagicMock:
    proc = MagicMock(spec=subprocess.CompletedProcess)
    proc.returncode = returncode
    return proc


class TestRestartSemantics:
    def test_uses_try_restart_never_restart(self):
        """`try-restart` is a no-op on a stopped unit — a promotion must never
        START a daemon an operator deliberately stopped."""
        calls: list[list[str]] = []

        def runner(argv, **kw):
            calls.append(argv)
            return _ok()

        try_restart_serving("mlb", runner=runner)
        assert calls, "no systemctl call was made"
        for argv in calls:
            assert "try-restart" in argv
            assert "restart" not in [a for a in argv if a != "try-restart"]

    def test_user_scope_success_stops_before_sudo(self):
        """No privilege escalation when the user-scope bounce already worked."""
        calls: list[list[str]] = []

        def runner(argv, **kw):
            calls.append(argv)
            return _ok()

        out = try_restart_serving("nhl", runner=runner)
        assert out.restarted == ["sibyl-paper-nhl.service"]
        assert len(calls) == 1
        assert calls[0][:2] == ["systemctl", "--user"]

    def test_falls_back_to_system_scope(self):
        """mlb ships system-scope while nhl/nfl are user-scope — trying both
        absorbs that drift rather than encoding a map that rots."""
        calls: list[list[str]] = []

        def runner(argv, **kw):
            calls.append(argv)
            return _ok(0 if argv[0] == "sudo" else 1)

        out = try_restart_serving("mlb", runner=runner)
        assert out.restarted == ["sibyl-paper-mlb.service"]
        assert [c[0] for c in calls] == ["systemctl", "sudo"]
        assert "-n" in calls[1], "sudo must be non-interactive"

    def test_both_scopes_failing_is_not_an_error(self):
        """A stopped-or-absent unit in both scopes is normal (that silence is
        the paper-daemon watchdog's job, not the promotion's)."""
        out = try_restart_serving("nfl", runner=lambda argv, **kw: _ok(1))
        assert out.restarted == []
        assert out.errors == []


class TestNeverWedgesAPromotion:
    def test_subprocess_exception_is_captured_not_raised(self):
        def boom(argv, **kw):
            raise OSError("systemctl missing")

        out = try_restart_serving("crypto", runner=boom)
        assert out.restarted == []
        assert len(out.errors) == 2  # one per scope attempt, both recorded

    def test_dry_run_touches_nothing(self):
        calls = []
        out = try_restart_serving(
            "mlb", dry_run=True, runner=lambda argv, **kw: calls.append(argv) or _ok()
        )
        assert calls == []
        assert out.skipped_reason == "dry_run"

    def test_env_kill_switch(self, monkeypatch):
        monkeypatch.setenv("SIBYL_PROMOTION_RESTART", "0")
        calls = []
        out = try_restart_serving("mlb", runner=lambda argv, **kw: calls.append(argv) or _ok())
        assert calls == []
        assert "disabled" in (out.skipped_reason or "")

    def test_unmapped_domain_is_skipped_not_failed(self):
        """equities is deliberately absent — its serving is operator-pinned by
        recorded decision, so a promotion must not bounce it."""
        assert "equities" not in SERVING_UNITS
        out = try_restart_serving("equities", runner=lambda argv, **kw: _ok())
        assert out.restarted == []
        assert "no serving unit mapped" in (out.skipped_reason or "")


class TestHostMutationGuard:
    """Same chokepoint intent as paper_ledger's #1568 guard — this module
    shells out to systemctl against the real machine — but REFUSE-AND-RECORD
    rather than raise: a restart is an incidental side effect of the function
    under test (promotion tests call auto_promote_domain with a fake registry
    and shouldn't need to know this module exists), and skipping protects the
    machine just as completely as raising."""

    def test_refuses_real_systemctl_under_pytest(self):
        out = try_restart_serving("mlb")  # no runner= injected
        assert out.restarted == []
        assert "pytest" in (out.skipped_reason or "")

    def test_refusal_is_recorded_never_silent(self):
        """The whole point of refuse-over-raise is that it stays visible."""
        out = try_restart_serving("mlb")
        assert out.skipped_reason, "a refusal with no recorded reason is silent"

    def test_guard_does_not_fire_when_a_runner_is_injected(self):
        out = try_restart_serving("mlb", runner=lambda argv, **kw: _ok())
        assert out.restarted == ["sibyl-paper-mlb.service"]

    def test_dry_run_short_circuits_before_the_guard(self):
        """Ordering matters: dry-run is reported as dry_run, not as the
        pytest refusal — the distinction keeps the audit line honest about WHY
        nothing was restarted."""
        out = try_restart_serving("mlb", dry_run=True)
        assert out.skipped_reason == "dry_run"
