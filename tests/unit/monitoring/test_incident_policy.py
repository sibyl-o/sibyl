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


def test_inhibited_by_drawdown_via_reverse_map():
    # exercises the reverse-computed _INHIBITED_BY path (not the forward literal)
    assert p.inhibited_by("drawdown") == frozenset({"kill_switch"})


def test_fault_for_recovery():
    assert p.fault_for_recovery("paper_daemon_recovered") == "paper_daemon_down"
    assert p.fault_for_recovery("ledger_drift") is None


def test_non_incident_types_are_denied():
    # The two high-volume/research types that flooded the tracker (OPS 2026-07):
    # routine risk-gate rejections and SEC-scout notices are NOT incidents.
    assert p.is_incident_event_type("risk_breach") is False
    assert p.is_incident_event_type("sec_scout") is False


def test_allowlisted_types_are_incidents():
    for et in ("kill_switch", "ledger_drift", "system", "drawdown", "paper_daemon_down"):
        assert p.is_incident_event_type(et) is True, et
        assert p.is_known_incident_type(et) is True, et


def test_unknown_type_fails_open_but_is_not_known():
    # An AlertManager free-text title (event_type defaults to the title) must NOT
    # be silently dropped — fail OPEN — but is flagged as not-on-the-allowlist so
    # the ingress can log it for triage.
    assert p.is_incident_event_type("Signal Correlation Degraded") is True
    assert p.is_known_incident_type("Signal Correlation Degraded") is False


def test_risk_breach_not_on_positive_allowlist():
    assert "risk_breach" not in p.INCIDENT_EVENT_TYPES
    assert "sec_scout" not in p.INCIDENT_EVENT_TYPES
    assert "risk_breach" in p.NON_INCIDENT_EVENT_TYPES
    assert "sec_scout" in p.NON_INCIDENT_EVENT_TYPES
