"""Tests for CalibrationDriftAutoRefitSubscriber (P2A)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.monitoring.calibration_drift_alerting import (
    CalibrationDriftAutoRefitConfig,
    CalibrationDriftAutoRefitSubscriber,
)


def _event(domain: str, predicted_prob: float, outcome: bool) -> SettlementEvent:
    return SettlementEvent(
        contract_id=f"{domain}-test",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=0,
        side="yes",
        domain=domain,
        settled_at=datetime.now(UTC),
    )


def _runner_recording(records: list) -> object:
    """Test runner that records every subprocess invocation."""

    def _run(cmd, capture_output, text, timeout):
        records.append({"cmd": list(cmd), "timeout": timeout})
        return MagicMock(returncode=0, stdout="REJECT (OOS gate)", stderr="")

    return _run


class TestEnabledDomains:
    def test_disabled_domain_ignored(self, tmp_path: Path) -> None:
        """Domains outside enabled_domains never trigger refit."""
        runs: list = []
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=2,
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=tmp_path / "audit.jsonl",
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        # Drift signal but for a non-enabled domain
        for _ in range(50):
            sub.on_settlement(_event("crypto", predicted_prob=0.9, outcome=False))
        assert runs == []

    def test_enabled_domain_processed(self, tmp_path: Path) -> None:
        runs: list = []
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=2,
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=tmp_path / "audit.jsonl",
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        for _ in range(50):
            sub.on_settlement(_event("nhl", predicted_prob=0.9, outcome=False))
        assert len(runs) == 1
        assert runs[0]["cmd"][2] == "--domain"
        assert runs[0]["cmd"][3] == "nhl"
        assert "--apply" in runs[0]["cmd"]


class TestMinWindow:
    def test_below_min_window_no_refit(self, tmp_path: Path) -> None:
        """Drift signal in a small window doesn't fire."""
        runs: list = []
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=100,
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=tmp_path / "audit.jsonl",
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        # 99 events of strong miscalibration — short of min_window
        for _ in range(99):
            sub.on_settlement(_event("nhl", predicted_prob=0.9, outcome=False))
        assert runs == []


class TestDriftTriggers:
    def test_calibrated_no_trades_do_not_trigger_refit(self, tmp_path: Path) -> None:
        """90% NO confidence with 10% YES outcomes is calibrated, not drift."""
        runs: list = []
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=100,
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=tmp_path / "audit.jsonl",
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        for i in range(100):
            sub.on_settlement(
                replace(_event("nhl", predicted_prob=0.9, outcome=i % 10 == 0), side="no")
            )

        assert runs == []
        assert not cfg.audit_log_path.exists()

    def test_unknown_side_cannot_trigger_refit(self, tmp_path: Path) -> None:
        runs: list = []
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=2,
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=tmp_path / "audit.jsonl",
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        for _ in range(2):
            sub.on_settlement(
                replace(_event("nhl", predicted_prob=0.9, outcome=False), side="", side_known=False)
            )

        assert runs == []

    def test_mean_pred_delta_triggers(self, tmp_path: Path) -> None:
        """Mean predicted prob diverging from base rate triggers refit."""
        runs: list = []
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=20,
            max_mean_pred_delta=0.05,
            max_brier_threshold=0.99,  # Disable brier path
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=tmp_path / "audit.jsonl",
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        # Predict 0.8, true outcome 0.5 → 30pp delta
        for i in range(50):
            sub.on_settlement(_event("nhl", predicted_prob=0.8, outcome=i % 2 == 0))
        assert len(runs) == 1

    def test_brier_threshold_triggers(self, tmp_path: Path) -> None:
        """Absolute Brier exceeding threshold triggers refit."""
        runs: list = []
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=20,
            max_mean_pred_delta=0.99,  # Disable mean-pred path
            max_brier_threshold=0.30,
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=tmp_path / "audit.jsonl",
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        # Confident-wrong: predict 0.9, outcome 0 → squared error 0.81
        for _ in range(50):
            sub.on_settlement(_event("nhl", predicted_prob=0.9, outcome=False))
        assert len(runs) == 1

    def test_well_calibrated_no_refit(self, tmp_path: Path) -> None:
        """Predictions matching outcomes → no drift, no refit."""
        runs: list = []
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=20,
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=tmp_path / "audit.jsonl",
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        # Perfect calibration: predict 0.5, outcomes 50/50
        for i in range(100):
            sub.on_settlement(_event("nhl", predicted_prob=0.5, outcome=i % 2 == 0))
        assert runs == []


class TestRateLimit:
    def test_repeat_drift_within_interval_skipped(self, tmp_path: Path) -> None:
        """Two drift episodes within min_refit_interval = one refit."""
        runs: list = []
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=20,
            min_refit_interval_seconds=60.0,
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=tmp_path / "audit.jsonl",
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        for _ in range(50):
            sub.on_settlement(_event("nhl", predicted_prob=0.9, outcome=False))
        assert len(runs) == 1
        # More drift events arrive within the rate-limit window
        for _ in range(50):
            sub.on_settlement(_event("nhl", predicted_prob=0.9, outcome=False))
        assert len(runs) == 1  # Still 1; rate-limited


class TestAuditLog:
    def test_audit_log_written(self, tmp_path: Path) -> None:
        runs: list = []
        audit = tmp_path / "audit.jsonl"
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=20,
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=audit,
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        for _ in range(50):
            sub.on_settlement(_event("nhl", predicted_prob=0.9, outcome=False))
        assert audit.exists()
        line = audit.read_text().strip()
        entry = json.loads(line)
        assert entry["domain"] == "nhl"
        assert entry["status"] == "completed"
        assert entry["returncode"] == 0
        assert "trigger_metrics" in entry

    def test_audit_log_records_subprocess_failure(self, tmp_path: Path) -> None:
        """Subprocess crashes still get audit-logged."""
        audit = tmp_path / "audit.jsonl"

        def _failing_runner(cmd, capture_output, text, timeout):
            raise RuntimeError("kaboom")

        cfg = CalibrationDriftAutoRefitConfig(
            min_window=20,
            enabled_domains=frozenset({"nhl"}),
            audit_log_path=audit,
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_failing_runner)
        # Must not raise — bus delivery never crashes on subprocess failure
        for _ in range(50):
            sub.on_settlement(_event("nhl", predicted_prob=0.9, outcome=False))
        entry = json.loads(audit.read_text().strip().splitlines()[-1])
        assert entry["status"] == "exception"
        assert "kaboom" in entry["error"]


class TestPerDomainState:
    def test_each_domain_independent(self, tmp_path: Path) -> None:
        """nhl drifting doesn't trigger mlb refit; both can drift independently."""
        runs: list = []
        cfg = CalibrationDriftAutoRefitConfig(
            min_window=20,
            enabled_domains=frozenset({"nhl", "mlb"}),
            audit_log_path=tmp_path / "audit.jsonl",
        )
        sub = CalibrationDriftAutoRefitSubscriber(config=cfg, runner=_runner_recording(runs))
        for _ in range(50):
            sub.on_settlement(_event("nhl", predicted_prob=0.9, outcome=False))
        for _ in range(50):
            sub.on_settlement(_event("mlb", predicted_prob=0.9, outcome=False))
        assert len(runs) == 2
        domains = {r["cmd"][3] for r in runs}
        assert domains == {"nhl", "mlb"}
