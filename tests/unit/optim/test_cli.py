"""Smoke tests for the `sibyl optimize` CLI surface."""

from __future__ import annotations

from typer.testing import CliRunner

from sibyl.optim.cli import optim_app

runner = CliRunner()


def test_list_shows_artifacts():
    # Widen the (non-tty) rich console so the key isn't wrapped mid-word.
    result = runner.invoke(optim_app, ["list"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    assert "equities_analysis_prompts" in result.output


def test_prompt_unknown_artifact_errors():
    result = runner.invoke(optim_app, ["prompt", "no_such_artifact", "--repo-dir", "."])
    assert result.exit_code == 1
    assert "unknown artifact" in result.output


def test_prompt_unwired_reward_reports_phase(tmp_path):
    # equities reward builder is a Phase-4 stub → NotImplementedError surfaced cleanly.
    result = runner.invoke(
        optim_app,
        ["prompt", "equities_analysis_prompts", "--repo-dir", str(tmp_path)],
    )
    assert result.exit_code == 1
    assert "Phase 4" in result.output


def test_build_panel_unwired_reports_cleanly(tmp_path):
    result = runner.invoke(
        optim_app,
        ["build-panel", "equities_analysis_prompts", "--repo-dir", str(tmp_path)],
    )
    assert result.exit_code == 1
    assert "Phase 4" in result.output
