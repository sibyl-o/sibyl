"""Tests for the `sibyl revalidate-equities` CLI gate path.

Exercises the gate-only flow (--skip-retrain --no-persist) against
synthetic models with each of the three §5.1 verdict bands. The full
retrain + DB-persist + halt.json write paths are integration territory
and tested under tests/integration/.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sibyl.cli import app as root_app


def _make_model(
    tmp_path: Path,
    *,
    name: str,
    rank_ic: float,
    rank_ic_ir: float,
    hit_rate: float,
) -> Path:
    """Synthesize a minimal model dir with metadata.json + features file."""
    model_dir = tmp_path / "models" / name
    model_dir.mkdir(parents=True)
    (model_dir / "metadata.json").write_text(
        json.dumps(
            {
                "trained_at": "2026-05-10T12:00:00+00:00",
                "metrics": {
                    "rank_ic": rank_ic,
                    "rank_ic_ir": rank_ic_ir,
                    "hit_rate": hit_rate,
                },
                "n_features": 97,
                "model_type": "lambdarank",
            }
        )
    )
    (model_dir / "feature_names.json").write_text(json.dumps(["f1", "f2", "f3"]))
    return model_dir


@pytest.mark.parametrize(
    "rank_ic, rank_ic_ir, hit_rate, expected_exit",
    [
        # PASS — at-or-above all three thresholds
        (0.139, 1.056, 0.892, 0),
        (0.111, 0.84, 0.85, 0),
        # WARN — IC in [0.08, 0.111) regardless of IR/hit
        (0.10, 0.5, 0.5, 1),
        (0.08, 0.5, 0.5, 1),
        # WARN — IC clears but IR or hit short
        (0.139, 0.83, 0.9, 1),
        (0.139, 1.05, 0.84, 1),
        # HALT — IC strictly below floor
        (0.05, 1.0, 1.0, 2),
        (0.0, 1.0, 1.0, 2),
    ],
)
def test_gate_verdicts_round_trip(tmp_path, rank_ic, rank_ic_ir, hit_rate, expected_exit):
    model_dir = _make_model(
        tmp_path,
        name=f"equities_v9_test_{int(rank_ic * 1000)}",
        rank_ic=rank_ic,
        rank_ic_ir=rank_ic_ir,
        hit_rate=hit_rate,
    )
    runner = CliRunner()
    result = runner.invoke(
        root_app,
        [
            "revalidate-equities",
            "--tag",
            "test",
            "--model-dir",
            str(model_dir),
            "--skip-retrain",
            "--no-persist",
        ],
    )
    assert result.exit_code == expected_exit, result.output
    assert "Verdict:" in result.output


def test_skip_retrain_without_model_dir_exits_2(tmp_path):
    runner = CliRunner()
    result = runner.invoke(
        root_app,
        ["revalidate-equities", "--tag", "test", "--skip-retrain", "--no-persist"],
    )
    assert result.exit_code == 2


def test_missing_model_dir_exits_2(tmp_path):
    runner = CliRunner()
    result = runner.invoke(
        root_app,
        [
            "revalidate-equities",
            "--tag",
            "test",
            "--model-dir",
            str(tmp_path / "does-not-exist"),
            "--skip-retrain",
            "--no-persist",
        ],
    )
    assert result.exit_code == 2


def test_metadata_without_metrics_exits_2(tmp_path):
    """Metadata that lacks any of the three required metrics is a hard
    failure — we don't want to silently default a missing IC to 0 and
    HALT spuriously."""
    model_dir = tmp_path / "broken"
    model_dir.mkdir()
    (model_dir / "metadata.json").write_text(json.dumps({"model_type": "lambdarank"}))

    runner = CliRunner()
    result = runner.invoke(
        root_app,
        [
            "revalidate-equities",
            "--tag",
            "test",
            "--model-dir",
            str(model_dir),
            "--skip-retrain",
            "--no-persist",
        ],
    )
    assert result.exit_code == 2
    assert "Failed to read metrics" in result.output
