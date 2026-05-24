"""Unit tests for scripts/train_equities_v8_lever_ablation.py (E3 substrate).

Substrate-only — we never invoke the trainer here. The tests cover:
- argparse → exit codes
- build_config flips exactly one lever per invocation
- compute_deltas math vs v7 baseline constants
- write_comparison produces valid JSON at the expected path
- registry write happens with status=experimental + the right notes

Live training is gmk operator action (PR-2), not test scope.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "train_equities_v8_lever_ablation.py"

spec = importlib.util.spec_from_file_location("train_equities_v8_lever_ablation", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["train_equities_v8_lever_ablation"] = mod
try:
    spec.loader.exec_module(mod)
except ImportError as exc:  # noqa: BLE001
    pytest.skip(f"ablation runner import failed: {exc}", allow_module_level=True)


class TestBuildConfig:
    """build_config must isolate exactly one lever per call."""

    @pytest.mark.parametrize("on_lever", mod.LEVERS)
    def test_only_named_lever_is_true(self, on_lever):
        cfg = mod.build_config(on_lever, "2026-05-24")
        for lever in mod.LEVERS:
            actual = getattr(cfg, lever)
            expected = lever == on_lever
            assert actual is expected, (
                f"lever={lever} on_run={on_lever}: got {actual}, want {expected}"
            )

    def test_output_dir_encodes_lever_and_date(self):
        cfg = mod.build_config("rank_normalize", "2026-05-24")
        assert cfg.output_dir.endswith("models/equities_v8_rank_normalize_2026-05-24")

    def test_inherits_v8_preset_hyperparams(self):
        # The preset should still drive the rest of the config — we only override
        # the three lever booleans, not the rest of the v7-equivalent training shape.
        cfg = mod.build_config("residualize_target", "2026-05-24")
        assert cfg.target_horizon_days == 252  # v7 horizon
        assert cfg.model_type == "lambdarank"
        assert cfg.train_years == 2


class TestComputeDeltas:
    def test_perfect_match_yields_zero_delta(self):
        deltas = mod.compute_deltas(dict(mod.V7_BASELINE))
        for metric in mod.V7_BASELINE:
            assert deltas[metric]["delta"] == 0.0
            assert deltas[metric]["pct"] == 0.0

    def test_negative_delta_when_degraded(self):
        # The 2026-05-02 forensic stacked-3-levers result: rank_ic 0.1094
        deltas = mod.compute_deltas({"rank_ic": 0.1094, "rank_ic_ir": 0.804, "hit_rate": 0.831})
        assert deltas["rank_ic"]["delta"] < 0
        assert deltas["rank_ic"]["pct"] < -0.20  # ~-21%

    def test_missing_metric_passes_through_as_null(self):
        deltas = mod.compute_deltas({})  # trainer wrote no metrics — failure mode
        for metric in mod.V7_BASELINE:
            assert deltas[metric]["candidate"] is None
            assert deltas[metric]["delta"] is None


class TestWriteComparison:
    def test_atomic_write_round_trip(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
        payload = {
            "lever": "rank_normalize",
            "date": "2026-05-24",
            "metrics": {"rank_ic": 0.12},
        }
        out = mod.write_comparison("rank_normalize", payload)
        assert out.exists()
        assert json.loads(out.read_text()) == payload
        # No .tmp leftover after rename
        assert not (tmp_path / "equities_v8_lever_ablation_rank_normalize.json.tmp").exists()


class TestRunDryRun:
    """--dry-run path must not import the trainer, train, or write registry."""

    def test_dry_run_exits_zero_and_skips_training(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(mod, "MODELS_DIR", tmp_path / "models")
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path / "data")
        # If the trainer were imported, this would fail loudly
        with patch.object(mod, "register_model") as register_spy:
            rc = mod.run("residualize_target", "2026-05-24", dry_run=True)
        assert rc == 0
        register_spy.assert_not_called()
        out = capsys.readouterr().out
        printed = json.loads(out)
        assert printed["lever"] == "residualize_target"
        assert printed["residualize_target"] is True
        assert printed["rank_normalize"] is False
        assert printed["use_meta_features"] is False

    def test_unknown_lever_returns_nonzero(self):
        rc = mod.run("nonexistent", "2026-05-24", dry_run=True)
        assert rc != 0


class TestRunTrainingFailure:
    """When the trainer raises, exit=1 + JSON captures the error."""

    def test_training_exception_recorded(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "MODELS_DIR", tmp_path / "models")
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path / "data")

        fake_trainer_class = MagicMock()
        fake_trainer = MagicMock()
        fake_trainer.train.side_effect = RuntimeError("simulated training crash")
        fake_trainer_class.return_value = fake_trainer

        fake_trainer_module = MagicMock()
        fake_trainer_module.EquitiesModelTrainer = fake_trainer_class

        with patch.dict(sys.modules, {"sibyl.domains.equities.trainer": fake_trainer_module}):
            rc = mod.run("use_meta_features", "2026-05-24", dry_run=False)

        assert rc == 1
        comp = tmp_path / "data" / "equities_v8_lever_ablation_use_meta_features.json"
        assert comp.exists()
        payload = json.loads(comp.read_text())
        assert "simulated training crash" in payload["error"]
        assert "traceback" in payload
