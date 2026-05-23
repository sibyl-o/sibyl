"""Unit tests for the F11 _lift_from_registry dispatch path.

PR #340 wired NFL/MLB/NHL/Weather/Economics dispatch to
``_lift_from_registry`` which extracts metrics directly from the
registered model entry. The original implementation always returned
the production entry's metrics regardless of which ``model_dir`` was
passed — that worked for the baseline-freeze caller but silently broke
the candidate-eval path (``ci_backtest_candidate.py``), where the
function is called with the candidate's path and the gate then
compared production-vs-production (trivial pass).

This test file covers the substrate-activation fix (2026-05-23): the
function now matches by ``path == model_dir`` first, then falls back
to ``status == "production"``.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
FREEZE_PATH = REPO_ROOT / "scripts" / "freeze_baseline.py"


def _load_freeze_module(registry_path: Path):
    """Import freeze_baseline with REGISTRY_PATH pointed at a fixture."""
    spec = importlib.util.spec_from_file_location("freeze_baseline_test", FREEZE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.REGISTRY_PATH = registry_path
    return mod


def _write_registry(tmp_path: Path, entries: dict[str, dict[str, Any]]) -> Path:
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps(entries))
    return registry_path


class TestLiftFromRegistryByPath:
    def test_candidate_path_match_returns_candidate_metrics(self, tmp_path):
        prod_path = tmp_path / "models" / "nfl_v3"
        cand_path = tmp_path / "models" / "nfl_v4_candidate"
        prod_path.mkdir(parents=True)
        cand_path.mkdir(parents=True)
        registry_path = _write_registry(
            tmp_path,
            {
                "nfl_v3": {
                    "domain": "nfl",
                    "status": "production",
                    "path": str(prod_path),
                    "metrics": {"win_accuracy": 0.618, "brier": 0.21},
                },
                "nfl_v4_candidate": {
                    "domain": "nfl",
                    "status": "candidate",
                    "path": str(cand_path),
                    "metrics": {"win_accuracy": 0.642, "brier": 0.19},
                },
            },
        )
        freeze_mod = _load_freeze_module(registry_path)
        metrics = freeze_mod._lift_from_registry(
            domain="nfl", model_dir=str(cand_path), window_days=252
        )
        # Candidate path → candidate metrics, not the production line.
        assert metrics["win_accuracy"] == pytest.approx(0.642)
        assert metrics["brier"] == pytest.approx(0.19)

    def test_no_model_dir_falls_back_to_production(self, tmp_path):
        prod_path = tmp_path / "models" / "mlb_v1"
        prod_path.mkdir(parents=True)
        registry_path = _write_registry(
            tmp_path,
            {
                "mlb_v1": {
                    "domain": "mlb",
                    "status": "production",
                    "path": str(prod_path),
                    "metrics": {"win_accuracy": 0.541, "brier": 0.231},
                },
                "mlb_v0_experimental": {
                    "domain": "mlb",
                    "status": "experimental",
                    "path": str(tmp_path / "models" / "mlb_v0_experimental"),
                    "metrics": {"win_accuracy": 0.502, "brier": 0.249},
                },
            },
        )
        freeze_mod = _load_freeze_module(registry_path)
        # When model_dir is empty (baseline-freeze caller), fall back
        # to the production entry.
        metrics = freeze_mod._lift_from_registry(domain="mlb", model_dir="", window_days=252)
        assert metrics["win_accuracy"] == pytest.approx(0.541)

    def test_path_match_outranks_status_match(self, tmp_path):
        # If the path matches a non-production entry, return THAT entry's
        # metrics (candidate-eval semantics) — not the production fallback.
        prod_path = tmp_path / "models" / "weather_v2"
        cand_path = tmp_path / "models" / "weather_v3_candidate"
        prod_path.mkdir(parents=True)
        cand_path.mkdir(parents=True)
        registry_path = _write_registry(
            tmp_path,
            {
                "weather_v2": {
                    "domain": "weather",
                    "status": "production",
                    "path": str(prod_path),
                    "metrics": {"directional_accuracy": 0.61, "crps": 0.18},
                },
                "weather_v3_candidate": {
                    "domain": "weather",
                    "status": "candidate",
                    "path": str(cand_path),
                    "metrics": {"directional_accuracy": 0.66, "crps": 0.15},
                },
            },
        )
        freeze_mod = _load_freeze_module(registry_path)
        metrics = freeze_mod._lift_from_registry(
            domain="weather", model_dir=str(cand_path), window_days=252
        )
        assert metrics["directional_accuracy"] == pytest.approx(0.66)

    def test_path_match_uses_resolved_paths(self, tmp_path):
        # A symlink or relative path passed to model_dir should still
        # match the canonical registered path. Use resolve() semantics.
        prod_path = tmp_path / "models" / "nhl_v1"
        prod_path.mkdir(parents=True)
        registry_path = _write_registry(
            tmp_path,
            {
                "nhl_v1": {
                    "domain": "nhl",
                    "status": "production",
                    "path": str(prod_path),
                    "metrics": {"win_accuracy": 0.585, "brier": 0.221},
                },
            },
        )
        freeze_mod = _load_freeze_module(registry_path)
        # Use a path that resolves to the same place but is not
        # string-identical.
        nonresolved = tmp_path / "models" / ".." / "models" / "nhl_v1"
        metrics = freeze_mod._lift_from_registry(
            domain="nhl", model_dir=str(nonresolved), window_days=252
        )
        assert metrics["win_accuracy"] == pytest.approx(0.585)


class TestHitRateAliasing:
    def test_win_accuracy_aliased_to_hit_rate(self, tmp_path):
        prod_path = tmp_path / "models" / "nfl_prod"
        prod_path.mkdir(parents=True)
        registry_path = _write_registry(
            tmp_path,
            {
                "nfl_prod": {
                    "domain": "nfl",
                    "status": "production",
                    "path": str(prod_path),
                    "metrics": {"win_accuracy": 0.618, "brier": 0.21},
                },
            },
        )
        freeze_mod = _load_freeze_module(registry_path)
        metrics = freeze_mod._lift_from_registry(domain="nfl", model_dir="", window_days=252)
        assert metrics["hit_rate"] == pytest.approx(0.618)

    def test_directional_accuracy_aliased_for_economics(self, tmp_path):
        # Economics' natural metric is directional_accuracy; alias must
        # populate the hit_rate key that promotion_gate.decide reads.
        prod_path = tmp_path / "models" / "econ_v1"
        prod_path.mkdir(parents=True)
        registry_path = _write_registry(
            tmp_path,
            {
                "econ_v1": {
                    "domain": "economics",
                    "status": "production",
                    "path": str(prod_path),
                    "metrics": {"directional_accuracy": 0.71, "brier": 0.18},
                },
            },
        )
        freeze_mod = _load_freeze_module(registry_path)
        metrics = freeze_mod._lift_from_registry(domain="economics", model_dir="", window_days=252)
        assert metrics["hit_rate"] == pytest.approx(0.71)

    def test_explicit_hit_rate_not_overwritten(self, tmp_path):
        prod_path = tmp_path / "models" / "x"
        prod_path.mkdir(parents=True)
        registry_path = _write_registry(
            tmp_path,
            {
                "model_x": {
                    "domain": "nfl",
                    "status": "production",
                    "path": str(prod_path),
                    "metrics": {"hit_rate": 0.700, "win_accuracy": 0.618},
                },
            },
        )
        freeze_mod = _load_freeze_module(registry_path)
        metrics = freeze_mod._lift_from_registry(domain="nfl", model_dir="", window_days=252)
        # Explicit hit_rate wins; the alias does not clobber it.
        assert metrics["hit_rate"] == pytest.approx(0.700)


class TestNoMatch:
    def test_unknown_path_and_no_production_returns_empty(self, tmp_path):
        registry_path = _write_registry(
            tmp_path,
            {
                "experimental_only": {
                    "domain": "futures",
                    "status": "experimental",
                    "path": str(tmp_path / "models" / "futures_exp"),
                    "metrics": {"sharpe": 1.2},
                },
            },
        )
        freeze_mod = _load_freeze_module(registry_path)
        metrics = freeze_mod._lift_from_registry(
            domain="futures",
            model_dir=str(tmp_path / "models" / "wrong_path"),
            window_days=252,
        )
        assert metrics == {}
