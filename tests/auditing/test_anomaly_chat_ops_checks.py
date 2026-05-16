"""Tests for sibyl.auditing.checks.anomaly + .chat_ops (Phase B #4 + #5)."""

from __future__ import annotations

from pathlib import Path

from sibyl.auditing.checks.anomaly import (
    _EXPECTED_PUBLISHERS,
    check_anomaly_publisher_coverage,
)
from sibyl.auditing.checks.chat_ops import (
    _MIGRATION_010,
    _TRIGGER_NAME,
    check_migration_010_defines_trigger,
)

# ── anomaly publisher coverage ────────────────────────────────────


def test_anomaly_check_emits_one_finding_per_publisher() -> None:
    findings = check_anomaly_publisher_coverage()
    assert len(findings) == len(_EXPECTED_PUBLISHERS)


def test_anomaly_check_passes_against_live_repo() -> None:
    """All 4 publishers exist in main as of audit closure."""
    findings = check_anomaly_publisher_coverage()
    failures = [f for f in findings if not f.ok]
    assert failures == [], (
        f"unexpected publisher findings: {[(f.surface, f.summary) for f in failures]}"
    )


def test_anomaly_check_flags_missing_publisher_source(monkeypatch, tmp_path: Path) -> None:
    """If a publisher source file goes missing, flag WARN per file."""
    fake_publishers = [
        ("drift", tmp_path / "nope.py", 'subscriber.handle("drift_detected"'),
    ]
    monkeypatch.setattr("sibyl.auditing.checks.anomaly._EXPECTED_PUBLISHERS", fake_publishers)
    findings = check_anomaly_publisher_coverage()
    assert len(findings) == 1
    assert findings[0].severity == "warn"
    assert "missing" in findings[0].summary


def test_anomaly_check_flags_missing_pattern(monkeypatch, tmp_path: Path) -> None:
    """If the publisher file exists but the call-site pattern is gone, WARN."""
    src = tmp_path / "fake.py"
    src.write_text("# nothing to see here\n")
    fake_publishers = [("drift", src, 'subscriber.handle\\("drift_detected"')]
    monkeypatch.setattr("sibyl.auditing.checks.anomaly._EXPECTED_PUBLISHERS", fake_publishers)
    findings = check_anomaly_publisher_coverage()
    assert len(findings) == 1
    assert findings[0].severity == "warn"
    assert "removed" in findings[0].summary


# ── migration 010 trigger ─────────────────────────────────────────


def test_migration_010_check_passes_in_live_repo() -> None:
    """Migration 010 must define trg_chat_actions_notify."""
    f = check_migration_010_defines_trigger()
    assert f.ok is True
    assert _TRIGGER_NAME in f.summary or _TRIGGER_NAME in str(f.detail)


def test_migration_010_warn_when_missing(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("sibyl.auditing.checks.chat_ops._MIGRATION_010", tmp_path / "nope.py")
    f = check_migration_010_defines_trigger()
    assert f.ok is False
    assert "missing" in f.summary


def test_migration_010_warn_when_trigger_name_removed(monkeypatch, tmp_path: Path) -> None:
    migration = tmp_path / "010_chat_actions_notify.py"
    migration.write_text("# migration without the expected trigger name\n")
    monkeypatch.setattr("sibyl.auditing.checks.chat_ops._MIGRATION_010", migration)
    f = check_migration_010_defines_trigger()
    assert f.ok is False
    assert "no longer defines" in f.summary


def test_migration_010_in_live_repo_actually_defines_trigger() -> None:
    """Sanity: the real migration file contains the trigger name."""
    assert _MIGRATION_010.is_file()
    assert _TRIGGER_NAME in _MIGRATION_010.read_text()
