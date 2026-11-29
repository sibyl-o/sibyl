"""Tests for the stale-halt scrubber (W7.1, task #57)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from sibyl.monitoring.decision_support import HaltContext

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "clear_stale_halts.py"


@pytest.fixture(scope="module")
def scrubber():
    spec = importlib.util.spec_from_file_location("clear_stale_halts", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["clear_stale_halts"] = module
    spec.loader.exec_module(module)
    return module


def _make_halt(strategy: str = "Crypto", age_s: int = 90_000, reason: str = "daily_loss"):
    """Build a HaltContext that looks like one from list_active_halts."""
    return HaltContext(
        strategy=strategy,
        halted=True,
        halt_type="auto",
        reason=reason,
        layer="KillSwitch",
        halted_at="2026-05-20T00:00:00+00:00",
        age_s=age_s,
        halted_by=None,
        threshold=None,
        current_value=None,
        exceeded_pct=None,
    )


class TestStaleHaltClears:
    def test_clears_when_old_and_no_evidence(self, scrubber):
        """Halt is 25h old + sibyl_events has no recent kill_switch/risk_breach
        for the domain → scrubber clears it AND writes a lesson row.
        """
        halt = _make_halt(age_s=25 * 3600)
        with (
            patch.object(scrubber, "_load_paper_states", return_value=[]),
            patch("sibyl.monitoring.decision_support.list_active_halts", return_value=[halt]),
            patch.object(scrubber, "_fetch_recent_risk_events", return_value={}),
            patch("sibyl.monitoring.strategy_kill_switch.clear_halt", return_value=True) as ch,
            patch.object(scrubber, "_write_lesson") as wl,
        ):
            n_cleared, n_skipped, decisions = scrubber.scrub()

        assert n_cleared == 1
        assert n_skipped == 0
        assert decisions[0]["action"] == "cleared"
        ch.assert_called_once_with("Crypto", reason="auto_clear_stale")
        # Lesson must record the audit trail with the original halt reason.
        wl.assert_called_once()
        args, kwargs = wl.call_args
        assert args[0] == "Crypto"
        assert "daily_loss" in str(args)


class TestSkipPaths:
    def test_skips_young_halt(self, scrubber):
        """Halt is only 5h old (< 24h default) → never touched, even
        without recent risk evidence. The freshness guard prevents the
        scrubber from racing the operator: a brand-new halt should not
        be cleared automatically before the operator has a chance to
        investigate.
        """
        halt = _make_halt(age_s=5 * 3600)
        with (
            patch.object(scrubber, "_load_paper_states", return_value=[]),
            patch("sibyl.monitoring.decision_support.list_active_halts", return_value=[halt]),
            patch.object(scrubber, "_fetch_recent_risk_events", return_value={}),
            patch("sibyl.monitoring.strategy_kill_switch.clear_halt") as ch,
        ):
            n_cleared, n_skipped, decisions = scrubber.scrub()

        assert n_cleared == 0
        assert n_skipped == 1
        assert decisions[0]["action"] == "skip"
        assert decisions[0]["skip_reason"] == "too_young"
        ch.assert_not_called()

    def test_skips_when_recent_risk_evidence_exists(self, scrubber):
        """Halt is 25h old BUT there's a kill_switch event in sibyl_events
        for the same domain within the last 24h → leave it alone. This
        is the load-bearing safety guard: if risk_breach is still firing
        the operator should investigate, not get the halt auto-cleared
        underneath them.
        """
        halt = _make_halt(age_s=25 * 3600)
        with (
            patch.object(scrubber, "_load_paper_states", return_value=[]),
            patch("sibyl.monitoring.decision_support.list_active_halts", return_value=[halt]),
            patch.object(
                scrubber,
                "_fetch_recent_risk_events",
                return_value={"crypto": ["kill_switch"]},
            ),
            patch("sibyl.monitoring.strategy_kill_switch.clear_halt") as ch,
        ):
            n_cleared, n_skipped, decisions = scrubber.scrub()

        assert n_cleared == 0
        assert n_skipped == 1
        assert decisions[0]["skip_reason"] == "recent_evidence"
        ch.assert_not_called()

    def test_skips_when_age_unknown(self, scrubber):
        """``age_s=None`` (halted_at not parseable) → don't clear. This
        guard prevents an edge case where a corrupt halt-file header
        with no halted_at field would look 'arbitrarily old' and get
        auto-cleared.
        """
        halt = _make_halt(age_s=None)  # type: ignore[arg-type]
        with (
            patch.object(scrubber, "_load_paper_states", return_value=[]),
            patch("sibyl.monitoring.decision_support.list_active_halts", return_value=[halt]),
            patch.object(scrubber, "_fetch_recent_risk_events", return_value={}),
            patch("sibyl.monitoring.strategy_kill_switch.clear_halt") as ch,
        ):
            n_cleared, n_skipped, decisions = scrubber.scrub()

        assert n_cleared == 0
        assert n_skipped == 1
        assert decisions[0]["skip_reason"] == "too_young"
        ch.assert_not_called()


class TestDryRun:
    def test_dry_run_reports_but_does_not_clear(self, scrubber):
        """``--dry-run`` produces decisions with action='would_clear'
        and never calls clear_halt or _write_lesson."""
        halt = _make_halt(age_s=48 * 3600)
        with (
            patch.object(scrubber, "_load_paper_states", return_value=[]),
            patch("sibyl.monitoring.decision_support.list_active_halts", return_value=[halt]),
            patch.object(scrubber, "_fetch_recent_risk_events", return_value={}),
            patch("sibyl.monitoring.strategy_kill_switch.clear_halt") as ch,
            patch.object(scrubber, "_write_lesson") as wl,
        ):
            n_cleared, n_skipped, decisions = scrubber.scrub(dry_run=True)

        assert n_cleared == 0
        assert decisions[0]["action"] == "would_clear"
        ch.assert_not_called()
        wl.assert_not_called()


class TestLessonsKindRegistered:
    def test_auto_clear_in_valid_kinds(self):
        """Smoke check: the scrubber writes lessons with kind='auto_clear';
        VALID_KINDS must include it or LessonsStore.write raises."""
        from sibyl.learning.lessons import VALID_KINDS

        assert "auto_clear" in VALID_KINDS


class TestPaperStateImportPath:
    def test_load_paper_states_import_resolves(self, scrubber):
        """Regression for the post-merge bug where _load_paper_states
        imported a nonexistent module.

        The original W7 PR pointed at ``sibyl.monitoring.dashboard_data_reader``
        which doesn't exist — DashboardDataReader lives in
        ``sibyl.monitoring.ops_dashboard``. The pre-merge tests all
        patched ``_load_paper_states`` wholesale, so the bad import never
        ran. This test calls the helper without patching so the import
        statement is exercised; ImportError here means a future refactor
        moved DashboardDataReader and broke the scrubber.
        """
        from unittest.mock import patch

        # Patch read_paper_states() to a no-op so we don't need a working
        # DB. The point is the IMPORT must succeed — not the call.
        with patch(
            "sibyl.monitoring.ops_dashboard.DashboardDataReader.read_paper_states",
            return_value=[],
        ):
            result = scrubber._load_paper_states()
        assert result == []


class TestRuinLatchIsKept:
    def test_an_old_ruin_latch_is_skipped_not_cleared(self, scrubber):
        """However stale, a ruin latch is the operator's (`--ruin`), never the scrubber's."""
        from sibyl.monitoring.strategy_kill_switch import RuinClearRefused

        halt = _make_halt(strategy="MLB", age_s=72 * 3600, reason="ruin")
        with (
            patch.object(scrubber, "_load_paper_states", return_value=[]),
            patch("sibyl.monitoring.decision_support.list_active_halts", return_value=[halt]),
            patch.object(scrubber, "_fetch_recent_risk_events", return_value={}),
            patch(
                "sibyl.monitoring.strategy_kill_switch.clear_halt",
                side_effect=RuinClearRefused("refused: ruin"),
            ),
            patch.object(scrubber, "_write_lesson") as wl,
        ):
            n_cleared, n_skipped, decisions = scrubber.scrub()

        assert (n_cleared, n_skipped) == (0, 1)
        assert decisions[0]["skip_reason"] == "ruin_latch"
        wl.assert_not_called()
