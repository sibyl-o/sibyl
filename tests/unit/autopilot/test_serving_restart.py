"""Tests for the promotion → serving try-restart hook (P0-4b).

Contract: a registry tier flip must SCHEDULE propagation instead of waiting for
an incidental restart (paper daemons resolve `@production` / `@paper_active`
once at startup). Every failure mode must be inert — the registry flip is the
durable decision and a restart problem must never undo or wedge it.
"""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock

import pytest

from sibyl.autopilot.serving_restart import (
    SERVING_UNITS,
    restart_after_promotion,
    try_restart_serving,
)


def _ok(returncode: int = 0) -> MagicMock:
    proc = MagicMock(spec=subprocess.CompletedProcess)
    proc.returncode = returncode
    return proc


class TestRestartSemantics:
    def test_successful_noop_is_accepted_but_not_a_confirmed_restart(self):
        """A stopped unit accepts try-restart without starting a process."""
        out = try_restart_serving(
            "mlb", runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", "")
        )
        assert out.restarted == []
        receipt = out.as_dict()
        assert receipt["accepted_requests"] == [
            "sibyl-paper-mlb.service (systemctl)",
            "sibyl-paper-mlb.service (sudo)",
        ]
        assert receipt["serving_confirmed"] is False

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

    def test_both_scopes_attempted_even_after_a_success(self):
        """NO short-circuit — this test previously asserted the opposite.

        An earlier revision stopped after the user-scope leg succeeded, and
        this test pinned that as intended ("no privilege escalation when the
        user-scope bounce already worked"). It is a SPLIT BRAIN: a unit
        running in BOTH scopes (the repo ships exactly that drift) keeps a
        stale system-scope daemon serving the OLD model while the user-scope
        one picks up the new one — two daemons, two models, one domain, and a
        promotion log that claims success.

        `try-restart` is a no-op on a unit that is not running, so the second
        leg costs one cheap call and can never start something an operator
        deliberately stopped.
        """
        calls: list[list[str]] = []

        def runner(argv, **kw):
            calls.append(argv)
            return _ok()

        out = try_restart_serving("nhl", runner=runner)
        assert [c[0] for c in calls] == ["systemctl", "sudo"], "second scope was skipped"
        assert out.accepted_requests == [
            "sibyl-paper-nhl.service (systemctl)",
            "sibyl-paper-nhl.service (sudo)",
        ], "each scope that accepted the request must be recorded separately"
        assert out.restarted == []

    def test_falls_back_to_system_scope(self):
        """mlb ships system-scope while nhl/nfl are user-scope — trying both
        absorbs that drift rather than encoding a map that rots."""
        calls: list[list[str]] = []

        def runner(argv, **kw):
            calls.append(argv)
            return _ok(0 if argv[0] == "sudo" else 1)

        out = try_restart_serving("mlb", runner=runner)
        assert out.accepted_requests == ["sibyl-paper-mlb.service (sudo)"]
        assert out.restarted == []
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
        assert out.accepted_requests == [
            "sibyl-paper-mlb.service (systemctl)",
            "sibyl-paper-mlb.service (sudo)",
        ]


class TestPromotionBoundaryNeverReversesAPromotion:
    """`restart_after_promotion` is the ONLY entry point a promotion may call.

    `sports_promotion.auto_promote_domain` wraps its body in an
    `except Exception` that is FAIL-CLOSED BY CONTRACT. It calls the restart
    AFTER `registry.promote()` has already committed. So anything escaping the
    restart makes a durable, completed promotion get reported as FAILED —
    the same guard-vs-actuator asymmetry as the 2026-07-29 dx-paper incident,
    where a guard's view and the actuator's view disagreed about what happened.
    """

    def test_returns_a_plain_dict_so_callers_touch_nothing_that_can_raise(self):
        out = restart_after_promotion("mlb", dry_run=True)
        assert isinstance(out, dict)
        assert out["skipped_reason"] == "dry_run"

    @pytest.mark.parametrize(
        "boom",
        [
            Exception("ordinary"),
            KeyboardInterrupt(),  # a timeout landing mid-restart
            SystemExit(1),  # not an Exception subclass — would escape a plain guard
            BaseException("future guard raising outside the Exception hierarchy"),
        ],
    )
    def test_nothing_escapes_the_boundary(self, boom, monkeypatch):
        """BaseException-tight, deliberately. A promotion that already
        committed must never be undone by how the restart failed."""
        import sibyl.autopilot.serving_restart as mod

        def explode(*a, **kw):
            raise boom

        monkeypatch.setattr(mod, "try_restart_serving", explode)
        out = mod.restart_after_promotion("mlb")
        assert "restart_error" in out, "the failure must be recorded, never silent"
        assert out["serving_confirmed"] is False

    def test_sports_promotion_imports_the_boundary_not_the_raw_helper(self):
        """Regression pin: the sports path originally called the raw helper.

        A name check, because the failure it guards against is invisible in
        any green test — the promotion still happens, it is just LOGGED as a
        failure, and only a reader of the audit line would ever notice."""
        import sibyl.autopilot.sports_promotion as sp

        assert hasattr(sp, "restart_after_promotion")
        assert not hasattr(sp, "try_restart_serving"), (
            "sports_promotion must not hold the unguarded helper — its outer "
            "except is fail-closed and would report a committed promotion as failed"
        )

    def test_dry_run_short_circuits_before_the_guard(self):
        """Ordering matters: dry-run is reported as dry_run, not as the
        pytest refusal — the distinction keeps the audit line honest about WHY
        nothing was restarted."""
        out = try_restart_serving("mlb", dry_run=True)
        assert out.skipped_reason == "dry_run"
