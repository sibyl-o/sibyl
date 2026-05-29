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


def test_prompt_without_panel_reports_cleanly(tmp_path):
    # No frozen eval panel under repo_dir → clean error pointing at build-panel.
    result = runner.invoke(
        optim_app,
        ["prompt", "equities_analysis_prompts", "--repo-dir", str(tmp_path)],
    )
    assert result.exit_code == 1
    assert "eval panel not found" in result.output


def test_build_panel_without_data_reports_cleanly(tmp_path):
    # No data/equities under repo_dir → clean error, not a traceback.
    result = runner.invoke(
        optim_app,
        ["build-panel", "equities_analysis_prompts", "--repo-dir", str(tmp_path)],
    )
    assert result.exit_code == 1
    assert "prices/news" in result.output
