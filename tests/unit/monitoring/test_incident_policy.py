"""Tests for incident policy tables (pure)."""

from __future__ import annotations

from sibyl.monitoring import incident_policy as p


def test_actionable_excludes_info():
    assert p.is_actionable("critical") is True
    assert p.is_actionable("warning") is True
    assert p.is_actionable("info") is False


def test_recovery_pairing_known_and_unknown():
    assert p.recovery_for("paper_daemon_down") == "paper_daemon_recovered"
    assert p.recovery_for("ledger_drift") is None  # no natural recovery event
    assert p.is_recovery_event("paper_daemon_recovered") is True
    assert p.is_recovery_event("ledger_drift") is False


def test_kill_switch_inhibits_downstream():
    assert "risk_breach" in p.INHIBITS["kill_switch"]
    assert "drawdown" in p.INHIBITS["kill_switch"]
    assert p.inhibited_by("risk_breach") == frozenset({"kill_switch"})
    assert p.inhibited_by("ledger_drift") == frozenset()
