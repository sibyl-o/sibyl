"""Tests for scripts/equities_retrain_full_features.py.

Training takes 1-4 hours so we only exercise:
  * command-line builder picks the right flags for full vs lite
  * --dry-run exits without invoking subprocess
  * feature-importance diff produces sensible output on synthetic data
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def retrain_module():
    path = _SCRIPTS_DIR / "equities_retrain_full_features.py"
    spec = importlib.util.spec_from_file_location("equities_retrain_full_features", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["equities_retrain_full_features"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("equities_retrain_full_features", None)


# --------------------------------------------------- build_train_command


def test_build_full_feature_command(tmp_path, retrain_module):
    out = tmp_path / "models" / "equities_v99"
    cmd = retrain_module.build_train_command(
        output_dir=out,
        horizon=252,
        feature_set="full",
    )
    assert cmd[:5] == ["uv", "run", "sibyl", "train", "equities"]
    assert "--horizon" in cmd and "252" in cmd
    assert "--ranker" in cmd and "lambdarank" in cmd
    assert "--expanding" in cmd
    assert "--pbo" in cmd
    assert "--preset" in cmd and "v8" in cmd
    assert "--output" in cmd and str(out) in cmd


def test_build_lite_feature_command(tmp_path, retrain_module):
    out = tmp_path / "models" / "equities_v99"
    cmd = retrain_module.build_train_command(
        output_dir=out,
        horizon=126,
        feature_set="lite",
    )
    # lite uses --boruta instead of --preset v8
    assert "--preset" not in cmd
    assert "--boruta" in cmd
    assert "126" in cmd
    assert "--ranker" in cmd and "lambdarank" in cmd


def test_build_rejects_bad_feature_set(tmp_path, retrain_module):
    with pytest.raises(ValueError, match="feature_set"):
        retrain_module.build_train_command(
            output_dir=tmp_path, horizon=252, feature_set="xxl"
        )


# ----------------------------------------------------------- dry-run path


def test_dry_run_does_not_invoke_subprocess(tmp_path, retrain_module):
    calls: list = []

    def fail_runner(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("subprocess must NOT be invoked on --dry-run")

    summary = retrain_module.run(
        horizon=252,
        feature_set="full",
        dry_run=True,
        output_dir=tmp_path / "models" / "equities_retrain_dry",
        subprocess_runner=fail_runner,
    )
    assert calls == []
    assert summary["dry_run"] is True
    assert "command" in summary
    assert "dry_run_notes" in summary
    # And the output dir must NOT have been created
    assert not (tmp_path / "models" / "equities_retrain_dry").exists()


# --------------------------------------------------- feature-importance diff


def test_diff_feature_importance_added_and_dropped(tmp_path, retrain_module):
    v7 = tmp_path / "v7"
    cand = tmp_path / "cand"
    v7.mkdir()
    cand.mkdir()
    (v7 / "feature_importance.json").write_text(
        json.dumps(
            {f"f_shared_{i}": 10 - i for i in range(10)}
            | {f"f_v7_only_{i}": 5 - i for i in range(5)}
        )
    )
    (cand / "feature_importance.json").write_text(
        json.dumps(
            {f"f_shared_{i}": 11 - i for i in range(10)}
            | {f"f_new_{i}": 8 - i for i in range(5)}
        )
    )

    diff = retrain_module.diff_feature_importance(v7, cand, top_n=20)
    joined = "\n".join(diff)
    assert "added" in joined
    assert "dropped" in joined
    # At least one of the v7-only features should appear as dropped
    assert any("f_v7_only" in line for line in diff)
    assert any("f_new_" in line for line in diff)


def test_diff_feature_importance_empty_inputs(tmp_path, retrain_module):
    diff = retrain_module.diff_feature_importance(tmp_path / "a", tmp_path / "b", top_n=5)
    joined = "\n".join(diff).lower()
    # Both dirs missing → graceful "no data" message
    assert "no feature-importance data" in joined
