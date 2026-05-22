"""Tests for scripts/ci_backtest_candidate.py (F4 / A13).

The harness has 3 layers:
  1. Verdict assembly (pure: registry + baseline → verdict dict)
  2. Backtest invocation (impure: calls _run_walk_forward)
  3. Gate application (impure: imports promotion_gate.decide)

Tests mock layers 2 + 3 so layer 1's logic is exercised in isolation.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "ci_backtest_candidate.py"
_spec = importlib.util.spec_from_file_location("ci_backtest_candidate", _SCRIPT)
assert _spec is not None and _spec.loader is not None
harness = importlib.util.module_from_spec(_spec)
sys.modules["ci_backtest_candidate"] = harness
_spec.loader.exec_module(harness)


@pytest.fixture
def isolated_baseline_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the harness's BASELINE_DIR at a tmp dir so tests don't read
    the repo's real data/backtests/ files."""
    monkeypatch.setattr(harness, "BASELINE_DIR", tmp_path)
    return tmp_path


def _write_baseline(dir_: Path, domain: str, metrics: dict) -> None:
    """Helper: drop a baseline JSON in the test dir."""
    (dir_ / f"{domain}_production_baseline.json").write_text(
        json.dumps(
            {
                "model_id": f"{domain}_prod",
                "domain": domain,
                "window_days": 252,
                "computed_at": "2026-05-20T00:00:00+00:00",
                "metrics": metrics,
            }
        )
    )


class TestDeltas:
    def test_simple_relative_delta(self) -> None:
        deltas = harness._compute_deltas({"ic": 0.10}, {"ic": 0.12})
        assert deltas["ic"] == pytest.approx(0.20)

    def test_negative_baseline(self) -> None:
        deltas = harness._compute_deltas({"sharpe": -1.0}, {"sharpe": -0.5})
        # cand=-0.5, base=-1.0 → (-0.5 - -1.0) / |-1.0| = 0.5
        assert deltas["sharpe"] == pytest.approx(0.5)

    def test_zero_baseline_positive_cand(self) -> None:
        assert harness._compute_deltas({"hit": 0.0}, {"hit": 0.5})["hit"] == 1.0

    def test_zero_baseline_negative_cand(self) -> None:
        assert harness._compute_deltas({"hit": 0.0}, {"hit": -0.5})["hit"] == -1.0

    def test_zero_baseline_zero_cand(self) -> None:
        assert harness._compute_deltas({"hit": 0.0}, {"hit": 0.0})["hit"] == 0.0

    def test_missing_keys_skipped(self) -> None:
        deltas = harness._compute_deltas({"ic": 0.1, "x": 1.0}, {"ic": 0.12, "y": 2.0})
        assert "ic" in deltas
        assert "x" not in deltas
        assert "y" not in deltas

    def test_non_numeric_skipped(self) -> None:
        deltas = harness._compute_deltas({"ic": "n/a"}, {"ic": 0.12})  # type: ignore[arg-type]
        assert deltas == {}


class TestEvaluateOneVerdicts:
    """evaluate_one is the per-candidate dispatcher. Six verdict paths
    are reachable; this class tests each."""

    def test_missing_domain_in_registry(self, isolated_baseline_dir: Path) -> None:
        verdict = harness.evaluate_one("ghost", registry={})
        assert verdict["verdict"] == "MISSING_MODEL_ARTIFACT"
        assert "domain" in verdict["reason"].lower()

    def test_missing_model_path(self, isolated_baseline_dir: Path) -> None:
        registry = {"ghost": {"domain": "crypto", "path": "/nonexistent/path/zzz"}}
        verdict = harness.evaluate_one("ghost", registry=registry)
        assert verdict["verdict"] == "MISSING_MODEL_ARTIFACT"
        assert "/nonexistent/path/zzz" in verdict["reason"]

    def test_no_baseline(self, isolated_baseline_dir: Path, tmp_path: Path) -> None:
        # Real path but no baseline file dropped
        model_dir = tmp_path / "m"
        model_dir.mkdir()
        registry = {"c": {"domain": "crypto", "path": str(model_dir)}}
        verdict = harness.evaluate_one("c", registry=registry)
        assert verdict["verdict"] == "NO_BASELINE"
        assert "freeze_baseline.py" in verdict["reason"]

    def test_go_when_gate_passes(self, isolated_baseline_dir: Path, tmp_path: Path) -> None:
        _write_baseline(
            isolated_baseline_dir, "crypto", {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55}
        )
        model_dir = tmp_path / "m"
        model_dir.mkdir()
        registry = {"c": {"domain": "crypto", "path": str(model_dir)}}

        with patch.object(
            harness,
            "_run_candidate_backtest",
            return_value={"ic": 0.12, "sharpe": 1.2, "hit_rate": 0.58},
        ):
            with patch.object(harness, "_apply_gate", return_value=(True, "all metrics improved")):
                verdict = harness.evaluate_one("c", registry=registry)

        assert verdict["verdict"] == "GO"
        assert verdict["gate_pass"] is True
        assert verdict["baseline_id"] == "crypto_prod"
        assert verdict["deltas"]["ic"] == pytest.approx(0.20)

    def test_no_go_when_gate_rejects_all_negative(
        self, isolated_baseline_dir: Path, tmp_path: Path
    ) -> None:
        _write_baseline(isolated_baseline_dir, "crypto", {"ic": 0.10, "sharpe": 1.0})
        model_dir = tmp_path / "m"
        model_dir.mkdir()
        registry = {"c": {"domain": "crypto", "path": str(model_dir)}}

        with patch.object(
            harness, "_run_candidate_backtest", return_value={"ic": 0.05, "sharpe": 0.5}
        ):
            with patch.object(
                harness, "_apply_gate", return_value=(False, "regressed on ic + sharpe")
            ):
                verdict = harness.evaluate_one("c", registry=registry)

        assert verdict["verdict"] == "NO_GO"
        assert verdict["gate_pass"] is False

    def test_partial_when_some_positive_but_gate_rejects(
        self, isolated_baseline_dir: Path, tmp_path: Path
    ) -> None:
        """ic improved but sharpe regressed enough to fail the gate → PARTIAL."""
        _write_baseline(isolated_baseline_dir, "crypto", {"ic": 0.10, "sharpe": 1.0})
        model_dir = tmp_path / "m"
        model_dir.mkdir()
        registry = {"c": {"domain": "crypto", "path": str(model_dir)}}

        with patch.object(
            harness, "_run_candidate_backtest", return_value={"ic": 0.12, "sharpe": 0.5}
        ):
            with patch.object(
                harness, "_apply_gate", return_value=(False, "sharpe regression > threshold")
            ):
                verdict = harness.evaluate_one("c", registry=registry)

        assert verdict["verdict"] == "PARTIAL"

    def test_backtest_failed_on_empty_metrics(
        self, isolated_baseline_dir: Path, tmp_path: Path
    ) -> None:
        _write_baseline(isolated_baseline_dir, "crypto", {"ic": 0.10})
        model_dir = tmp_path / "m"
        model_dir.mkdir()
        registry = {"c": {"domain": "crypto", "path": str(model_dir)}}

        with patch.object(harness, "_run_candidate_backtest", return_value={}):
            verdict = harness.evaluate_one("c", registry=registry)
        assert verdict["verdict"] == "BACKTEST_FAILED"
        assert "empty metrics" in verdict["reason"]

    def test_backtest_failed_on_exception(
        self, isolated_baseline_dir: Path, tmp_path: Path
    ) -> None:
        _write_baseline(isolated_baseline_dir, "crypto", {"ic": 0.10})
        model_dir = tmp_path / "m"
        model_dir.mkdir()
        registry = {"c": {"domain": "crypto", "path": str(model_dir)}}

        with patch.object(
            harness, "_run_candidate_backtest", side_effect=RuntimeError("NaN explosion")
        ):
            verdict = harness.evaluate_one("c", registry=registry)
        assert verdict["verdict"] == "BACKTEST_FAILED"
        assert "NaN explosion" in verdict["reason"]

    def test_backtest_failed_on_gate_crash(
        self, isolated_baseline_dir: Path, tmp_path: Path
    ) -> None:
        """promotion_gate.decide crashing shouldn't silently swallow."""
        _write_baseline(isolated_baseline_dir, "crypto", {"ic": 0.10})
        model_dir = tmp_path / "m"
        model_dir.mkdir()
        registry = {"c": {"domain": "crypto", "path": str(model_dir)}}

        with patch.object(harness, "_run_candidate_backtest", return_value={"ic": 0.12}):
            with patch.object(harness, "_apply_gate", side_effect=ValueError("config malformed")):
                verdict = harness.evaluate_one("c", registry=registry)
        assert verdict["verdict"] == "BACKTEST_FAILED"
        assert "promotion_gate crashed" in verdict["reason"]


class TestMainExitCodes:
    def test_no_changes_exits_zero(self, tmp_path: Path) -> None:
        detection = tmp_path / "det.json"
        detection.write_text(json.dumps({"added": [], "modified": [], "domains_touched": []}))
        exit_code = harness.main(["--detection-json", str(detection)])
        assert exit_code == 0

    def test_no_baseline_exits_zero(
        self, tmp_path: Path, isolated_baseline_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """NO_BASELINE is a warning, not a CI block."""
        registry_path = tmp_path / "registry.json"
        registry_path.write_text(json.dumps({"c": {"domain": "crypto", "path": str(tmp_path)}}))
        monkeypatch.setattr(harness, "REGISTRY_PATH", registry_path)

        detection = tmp_path / "det.json"
        detection.write_text(
            json.dumps({"added": ["c"], "modified": [], "domains_touched": ["crypto"]})
        )

        exit_code = harness.main(["--detection-json", str(detection)])
        assert exit_code == 0

    def test_backtest_failed_exits_one(
        self, tmp_path: Path, isolated_baseline_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_baseline(isolated_baseline_dir, "crypto", {"ic": 0.10})
        model_dir = tmp_path / "m"
        model_dir.mkdir()
        registry_path = tmp_path / "registry.json"
        registry_path.write_text(json.dumps({"c": {"domain": "crypto", "path": str(model_dir)}}))
        monkeypatch.setattr(harness, "REGISTRY_PATH", registry_path)

        detection = tmp_path / "det.json"
        detection.write_text(
            json.dumps({"added": ["c"], "modified": [], "domains_touched": ["crypto"]})
        )

        with patch.object(harness, "_run_candidate_backtest", side_effect=RuntimeError("kaboom")):
            exit_code = harness.main(["--detection-json", str(detection)])
        assert exit_code == 1


class TestRiskOverrideSet:
    """F11 partial (audit 2026-05-21): SIBYL_RISK_OVERRIDE must be set
    before the autopilot import so disabled-layer configs (crypto) don't
    trip RiskManager's safety refusal during read-only backtest."""

    def test_run_candidate_backtest_sets_risk_override(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Calling _run_candidate_backtest sets SIBYL_RISK_OVERRIDE if unset."""
        monkeypatch.delenv("SIBYL_RISK_OVERRIDE", raising=False)
        model_dir = tmp_path / "m"
        model_dir.mkdir()

        with patch("sibyl.autopilot.retrain_loop._run_walk_forward", return_value={"ic": 0.1}):
            harness._run_candidate_backtest("crypto", str(model_dir))

        import os

        assert os.environ.get("SIBYL_RISK_OVERRIDE") == "candidate_backtest"

    def test_run_candidate_backtest_preserves_explicit_override(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If operator pre-set SIBYL_RISK_OVERRIDE, don't clobber it."""
        monkeypatch.setenv("SIBYL_RISK_OVERRIDE", "operator_set_reason")
        model_dir = tmp_path / "m"
        model_dir.mkdir()

        with patch("sibyl.autopilot.retrain_loop._run_walk_forward", return_value={"ic": 0.1}):
            harness._run_candidate_backtest("crypto", str(model_dir))

        import os

        assert os.environ.get("SIBYL_RISK_OVERRIDE") == "operator_set_reason"
