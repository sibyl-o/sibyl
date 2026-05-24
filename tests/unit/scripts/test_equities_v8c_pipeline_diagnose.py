"""Tests for ``scripts/equities_v8c_pipeline_diagnose.py``.

Read-only diagnostic: we exercise the three branch-points + the healthy
case + queue-unreadable. ``systemctl`` is mocked via ``subprocess.run``
patching; the queue is mocked via the imported class.
"""

from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "equities_v8c_pipeline_diagnose.py"


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    try:
        if "equities_v8c_pipeline_diagnose" in sys.modules:
            del sys.modules["equities_v8c_pipeline_diagnose"]
        return importlib.import_module("equities_v8c_pipeline_diagnose")
    finally:
        sys.path.pop(0)


def _make_rec(strategy: str, status: str, updated_at: str = "2026-05-24T00:00:00.000000Z") -> Any:
    rec = types.SimpleNamespace()
    rec.strategy = strategy
    rec.status = status
    rec.updated_at = updated_at
    return rec


def _mock_systemd_active(unit: str) -> Any:
    out = "ActiveState=active\nSubState=running\nMainPID=12345\n"
    return types.SimpleNamespace(stdout=out, returncode=0)


def _mock_systemd_dead(unit: str) -> Any:
    out = "ActiveState=failed\nSubState=failed\nMainPID=0\n"
    return types.SimpleNamespace(stdout=out, returncode=0)


def test_module_imports():
    mod = _load_module()
    assert hasattr(mod, "build_report")
    assert mod.V7_VARIANT == "equities_baseline"
    assert mod.V8C_VARIANT == "equities_v8c_shadow"


def test_classify_queue_empty_branch_3():
    mod = _load_module()
    queue = mod.QueueSummary(
        total_recs=0,
        by_status={},
        by_strategy={},
        filled_v7_count=0,
        filled_v8c_count=0,
    )
    assert mod.classify_branch_point([], queue) == "branch_3_queue_empty"


def test_classify_strategy_drift_branch_2():
    mod = _load_module()
    queue = mod.QueueSummary(
        total_recs=12,
        by_status={"filled": 12},
        by_strategy={"some_other_tag": 12},
        filled_v7_count=0,
        filled_v8c_count=0,
    )
    assert mod.classify_branch_point([], queue) == "branch_2_strategy_tag_drift"


def test_classify_daemon_down_branch_1():
    mod = _load_module()
    queue = mod.QueueSummary(
        total_recs=5,
        by_status={"filled": 3, "pending": 2},
        by_strategy={"equities_baseline": 3, "equities_v8c_shadow": 2},
        filled_v7_count=3,
        filled_v8c_count=0,
    )
    daemon = mod.DaemonStatus(
        unit="sibyl-paper-equities-v8c.service",
        active_state="failed",
        sub_state="failed",
        main_pid=0,
    )
    assert mod.classify_branch_point([daemon], queue) == "branch_1_daemon_down"


def test_classify_v8c_specific():
    """v7 fills landing, v8c not, but daemon shows active — could be config drift."""
    mod = _load_module()
    queue = mod.QueueSummary(
        total_recs=5,
        by_status={"filled": 5},
        by_strategy={"equities_baseline": 5},
        filled_v7_count=5,
        filled_v8c_count=0,
    )
    daemon = mod.DaemonStatus(
        unit="sibyl-paper-equities-v8c.service",
        active_state="active",
        sub_state="running",
        main_pid=123,
    )
    assert mod.classify_branch_point([daemon], queue) == "branch_1_or_2_v8c_specific"


def test_classify_healthy():
    mod = _load_module()
    queue = mod.QueueSummary(
        total_recs=10,
        by_status={"filled": 10},
        by_strategy={"equities_baseline": 5, "equities_v8c_shadow": 5},
        filled_v7_count=5,
        filled_v8c_count=5,
    )
    daemon = mod.DaemonStatus(
        unit="sibyl-paper-equities-v8c.service",
        active_state="active",
        sub_state="running",
        main_pid=123,
    )
    assert mod.classify_branch_point([daemon], queue) == "looks_healthy"


def test_classify_queue_unreadable():
    mod = _load_module()
    queue = mod.QueueSummary(
        total_recs=0,
        by_status={},
        by_strategy={},
        filled_v7_count=0,
        filled_v8c_count=0,
        error="import: ModuleNotFoundError",
    )
    assert mod.classify_branch_point([], queue) == "queue_unreadable"


def test_collect_daemon_active(monkeypatch):
    mod = _load_module()

    def fake_run(*a, **kw):
        return _mock_systemd_active("x")

    monkeypatch.setattr("subprocess.run", fake_run)
    status = mod.collect_daemon_status("sibyl-paper-equities.service")
    assert status.active_state == "active"
    assert status.sub_state == "running"
    assert status.main_pid == 12345
    assert status.error == ""


def test_collect_daemon_dead(monkeypatch):
    mod = _load_module()

    def fake_run(*a, **kw):
        return _mock_systemd_dead("x")

    monkeypatch.setattr("subprocess.run", fake_run)
    status = mod.collect_daemon_status("sibyl-paper-equities-v8c.service")
    assert status.active_state == "failed"
    assert status.main_pid == 0


def test_collect_daemon_systemctl_missing(monkeypatch):
    mod = _load_module()

    def fake_run(*a, **kw):
        raise FileNotFoundError("systemctl: not found")

    monkeypatch.setattr("subprocess.run", fake_run)
    status = mod.collect_daemon_status("sibyl-paper-equities.service")
    assert status.active_state == ""
    assert "systemctl: not found" in status.error


def test_collect_queue_summary_real(tmp_path, monkeypatch):
    """Smoke against the actual RecommendationQueue with a temp dir."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))

    from sibyl.monitoring.recommendations import RecommendationQueue, TradeRecommendation

    q = RecommendationQueue(tmp_path / "recommendations")
    # Two v7 fills, one v8c pending, one mystery-tag filled
    q.append(
        TradeRecommendation(
            request_id="r1",
            strategy="equities_baseline",
            ticker="AAPL",
            side="BUY",
            qty=1.0,
            est_price=200.0,
            est_notional_usd=200.0,
            reason="test",
            confidence=0.7,
            risk_cents=0,
            status="filled",
        )
    )
    q.append(
        TradeRecommendation(
            request_id="r2",
            strategy="equities_baseline",
            ticker="GOOG",
            side="BUY",
            qty=1.0,
            est_price=180.0,
            est_notional_usd=180.0,
            reason="test",
            confidence=0.6,
            risk_cents=0,
            status="filled",
        )
    )
    q.append(
        TradeRecommendation(
            request_id="r3",
            strategy="equities_v8c_shadow",
            ticker="MSFT",
            side="BUY",
            qty=1.0,
            est_price=400.0,
            est_notional_usd=400.0,
            reason="test",
            confidence=0.8,
            risk_cents=0,
            status="pending",
        )
    )
    q.append(
        TradeRecommendation(
            request_id="r4",
            strategy="some_drifted_tag",
            ticker="NVDA",
            side="BUY",
            qty=1.0,
            est_price=500.0,
            est_notional_usd=500.0,
            reason="test",
            confidence=0.9,
            risk_cents=0,
            status="filled",
        )
    )

    mod = _load_module()
    summary = mod.collect_queue_summary()
    assert summary.error == ""
    assert summary.total_recs == 4
    assert summary.by_status["filled"] == 3
    assert summary.by_status["pending"] == 1
    assert summary.filled_v7_count == 2
    assert summary.filled_v8c_count == 0  # v8c rec is pending, not filled
    assert "some_drifted_tag" in summary.sample_strategies_last_50


def test_build_report_shape(monkeypatch):
    """Full build_report under all-mocked dependencies."""
    mod = _load_module()
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: _mock_systemd_active("x"))
    monkeypatch.setattr(
        mod,
        "collect_queue_summary",
        lambda: mod.QueueSummary(
            total_recs=8,
            by_status={"filled": 8},
            by_strategy={"equities_baseline": 4, "equities_v8c_shadow": 4},
            filled_v7_count=4,
            filled_v8c_count=4,
        ),
    )

    report = mod.build_report()
    assert "as_of_utc" in report
    assert report["diagnosis"] == "looks_healthy"
    assert len(report["daemons"]) == 2
    assert report["queue"]["total_recs"] == 8
    # JSON-serializable
    json.dumps(report)


def test_hints_present_for_every_branch():
    mod = _load_module()
    for branch in (
        "branch_1_daemon_down",
        "branch_1_or_2_v8c_specific",
        "branch_2_strategy_tag_drift",
        "branch_3_queue_empty",
        "queue_unreadable",
        "looks_healthy",
    ):
        hints = mod._hints_for(branch)
        assert hints, f"no hints for {branch}"


def test_cli_smoketest(tmp_path, monkeypatch):
    """End-to-end: invoke the CLI and verify it returns JSON on stdout."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    import subprocess as sp

    proc = sp.run(
        [sys.executable, str(_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(_REPO_ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert "diagnosis" in payload
    assert "daemons" in payload
    assert "queue" in payload
