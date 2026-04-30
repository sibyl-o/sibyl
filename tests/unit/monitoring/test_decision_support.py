"""Tests for decision_support helpers.

Halt-context computation is the foundation of the dashboard rebuild —
every other decision-support endpoint hangs off the same pattern of
reading existing state and synthesizing actionable shapes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.monitoring import decision_support
from sibyl.monitoring.decision_support import (
    HaltContext,
    _build_halt_context,
    list_active_halts,
)


@pytest.fixture
def halt_dir(tmp_path, monkeypatch):
    """Return a tmp halt dir + monkeypatch the resolver to point at it."""
    d = tmp_path / "data" / "kill_switches"
    d.mkdir(parents=True)
    monkeypatch.setattr(decision_support, "_halt_dir", lambda: d)
    return d


def _write_halt(halt_dir: Path, strategy: str, reason: str, *, age_seconds: int = 0):
    halted_at = (datetime.now(UTC) - timedelta(seconds=age_seconds)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    payload = {
        "strategy": strategy,
        "halted_at": halted_at,
        "reason": reason,
        "cleared_at": None,
    }
    (halt_dir / f"{strategy}.halted").write_text(json.dumps(payload))


# ─── _build_halt_context ────────────────────────────────────────────────


class TestBuildHaltContext:
    def test_auto_reason_classifies_layer(self):
        ctx = _build_halt_context(
            strategy="paper_crypto",
            reason="daily_loss",
            halted_at="2026-04-30T10:00:00Z",
            age_s=120,
        )
        assert ctx.halt_type == "auto"
        assert ctx.layer == "KillSwitch"
        assert any("daily PnL" in step or "midnight" in step for step in ctx.recovery_checklist)

    def test_manual_reason_with_actor(self):
        ctx = _build_halt_context(
            strategy="paper_nhl",
            reason="manual: alice via cli",
            halted_at=None,
            age_s=None,
        )
        assert ctx.halt_type == "manual"
        assert ctx.halted_by == "alice"
        assert ctx.layer == "Operator"

    def test_manual_via_portal(self):
        ctx = _build_halt_context(
            strategy="paper_economics",
            reason="manual_halt_via_portal",
            halted_at=None,
            age_s=None,
        )
        assert ctx.halt_type == "manual"
        assert ctx.layer == "Operator"

    def test_unknown_reason_falls_through(self):
        ctx = _build_halt_context(
            strategy="paper_x",
            reason="weird-third-party-reason",
            halted_at=None,
            age_s=None,
        )
        assert ctx.halt_type == "unknown"
        assert ctx.layer is None
        # Default recovery hint should still be helpful
        assert any("audit trail" in step.lower() for step in ctx.recovery_checklist)

    def test_drawdown_reason_recovery_mentions_equity(self):
        ctx = _build_halt_context(
            strategy="paper_crypto",
            reason="drawdown",
            halted_at=None,
            age_s=None,
        )
        assert any("equity" in step.lower() for step in ctx.recovery_checklist)

    def test_consecutive_errors_recovery_mentions_connectivity(self):
        ctx = _build_halt_context(
            strategy="paper_kalshi",
            reason="consecutive_errors",
            halted_at=None,
            age_s=None,
        )
        assert any(
            "connectivity" in step.lower() or "auth" in step.lower()
            for step in ctx.recovery_checklist
        )


# ─── list_active_halts ──────────────────────────────────────────────────


class TestListActiveHalts:
    def test_empty_dir_returns_empty(self, halt_dir):
        assert list_active_halts() == []

    def test_single_halt(self, halt_dir):
        _write_halt(halt_dir, "paper_crypto", "daily_loss", age_seconds=300)
        out = list_active_halts()
        assert len(out) == 1
        assert out[0].strategy == "paper_crypto"
        assert out[0].halted is True
        assert out[0].halt_type == "auto"
        assert out[0].layer == "KillSwitch"
        # Age within tolerance
        assert out[0].age_s is not None
        assert 290 <= out[0].age_s <= 310

    def test_multiple_halts_sorted(self, halt_dir):
        _write_halt(halt_dir, "paper_economics", "manual: ops")
        _write_halt(halt_dir, "paper_crypto", "drawdown")
        _write_halt(halt_dir, "paper_nhl", "manual_halt_via_portal")
        out = list_active_halts()
        names = [c.strategy for c in out]
        # Sorted by file glob (alphabetical)
        assert names == sorted(names)
        assert len(out) == 3

    def test_cleared_halts_excluded(self, halt_dir):
        # A .halted file with cleared_at populated — defensive case
        payload = {
            "strategy": "paper_x",
            "halted_at": "2026-04-30T10:00:00Z",
            "reason": "drawdown",
            "cleared_at": "2026-04-30T11:00:00Z",
        }
        (halt_dir / "paper_x.halted").write_text(json.dumps(payload))
        assert list_active_halts() == []

    def test_corrupt_halt_file_skipped(self, halt_dir):
        (halt_dir / "paper_corrupt.halted").write_text("not json")
        _write_halt(halt_dir, "paper_ok", "drawdown")
        out = list_active_halts()
        assert len(out) == 1
        assert out[0].strategy == "paper_ok"

    def test_cleared_archive_files_ignored(self, halt_dir):
        # `.cleared.<ts>` files (the rename pattern from clear_halt) must
        # be ignored — only `.halted` files count as active.
        _write_halt(halt_dir, "paper_active", "drawdown")
        (halt_dir / "paper_old.cleared.1234567890").write_text(
            json.dumps({"strategy": "paper_old", "reason": "drawdown"})
        )
        out = list_active_halts()
        assert [c.strategy for c in out] == ["paper_active"]

    def test_paper_states_auto_halt_picked_up(self, halt_dir):
        """Auto-halts trip kill_switch.triggered but write no halt file.

        Mirrors the gmk 2026-04-30 production state where Economics /
        Crypto / NHL all showed kill_switch_active=True via /api/risk
        but data/kill_switches/ was empty.
        """
        paper_states = [
            {"label": "Economics", "kill_switch_active": True, "state_age_s": 600},
            {"label": "Crypto", "kill_switch_active": True, "state_age_s": 300},
            {"label": "Weather", "kill_switch_active": False},
        ]
        out = list_active_halts(paper_states=paper_states)
        labels = sorted(c.strategy for c in out)
        assert labels == ["Crypto", "Economics"]
        for c in out:
            assert c.halt_type == "auto"
            assert c.layer == "KillSwitch"
            assert c.reason == "auto_halt"
            assert any("audit trail" in step.lower() for step in c.recovery_checklist)

    def test_halt_file_takes_precedence_over_paper_state(self, halt_dir):
        """If a strategy has both a halt file (with reason) and an
        active paper state, the halt-file reason wins so the operator
        sees the real cause rather than the generic 'auto_halt'."""
        _write_halt(halt_dir, "Crypto", "drawdown", age_seconds=120)
        paper_states = [
            {"label": "Crypto", "kill_switch_active": True, "state_age_s": 300},
            {"label": "NHL", "kill_switch_active": True, "state_age_s": 600},
        ]
        out = list_active_halts(paper_states=paper_states)
        crypto = next(c for c in out if c.strategy == "Crypto")
        nhl = next(c for c in out if c.strategy == "NHL")
        assert crypto.reason == "drawdown"
        assert crypto.layer == "KillSwitch"
        assert nhl.reason == "auto_halt"


# ─── HaltContext.to_dict ────────────────────────────────────────────────


class TestHaltContextToDict:
    def test_round_trip(self):
        ctx = HaltContext(
            strategy="x",
            halted=True,
            halt_type="auto",
            reason="drawdown",
            layer="KillSwitch",
            halted_at="2026-04-30T10:00:00Z",
            age_s=300,
            halted_by=None,
            threshold=0.05,
            current_value=0.06,
            exceeded_pct=20.0,
            recovery_checklist=["a", "b"],
            detail={"foo": "bar"},
        )
        d = ctx.to_dict()
        assert d["strategy"] == "x"
        assert d["recovery_checklist"] == ["a", "b"]
        assert d["detail"] == {"foo": "bar"}
        assert d["exceeded_pct"] == 20.0
