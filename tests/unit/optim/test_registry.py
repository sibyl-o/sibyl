"""Unit tests for the optimization-run registry."""

from __future__ import annotations

import json

from sibyl.optim.registry import (
    CandidateRecord,
    OptimizationRun,
    active_bypass_flags,
    new_run_id,
    record_run,
)


def _run() -> OptimizationRun:
    return OptimizationRun(
        run_id="equities_analysis_prompts-20260529T000000Z-abc123",
        artifact_key="equities_analysis_prompts",
        started_at="2026-05-29T00:00:00+00:00",
        baseline_reward=0.10,
        winner_reward=0.13,
        winner_holdout_reward=0.12,
        winner_candidate_id="g2-i0-deadbeef",
        n_candidates=9,
        n_generations=2,
        diff_size=12,
        gate_report={"passed": True, "first_failure": None, "decisions": []},
        pr_url="https://example/pr/1",
        eval_set_hash="abcd1234",
        mutator_model="claude-haiku-4-5-20251001",
        bypass_flags=[],
        lineage=[CandidateRecord("g0-i0-x", None, 0, 0.10, 0)],
    )


def test_record_run_writes_json_and_jsonl(tmp_path):
    run = _run()
    path = record_run(run, base_dir=tmp_path)
    assert path.exists()
    data = json.loads(path.read_text())
    assert data["artifact_key"] == "equities_analysis_prompts"
    assert data["winner_holdout_reward"] == 0.12
    assert data["lineage"][0]["candidate_id"] == "g0-i0-x"

    jsonl = (tmp_path / "runs.jsonl").read_text().strip().splitlines()
    assert len(jsonl) == 1
    summary = json.loads(jsonl[0])
    assert summary["run_id"] == run.run_id
    assert summary["gate_passed"] is True


def test_record_run_appends(tmp_path):
    record_run(_run(), base_dir=tmp_path)
    record_run(_run(), base_dir=tmp_path)
    jsonl = (tmp_path / "runs.jsonl").read_text().strip().splitlines()
    assert len(jsonl) == 2


def test_active_bypass_flags(monkeypatch):
    monkeypatch.setenv("SIBYL_OPTIM_BYPASS_FITNESS", "1")
    monkeypatch.setenv("SIBYL_OPTIM_BYPASS_DIFF_SIZE", "false")  # not active
    flags = active_bypass_flags()
    assert "SIBYL_OPTIM_BYPASS_FITNESS" in flags
    assert "SIBYL_OPTIM_BYPASS_DIFF_SIZE" not in flags


def test_new_run_id_shape():
    rid = new_run_id("equities_analysis_prompts")
    assert rid.startswith("equities_analysis_prompts-")
    assert rid.count("-") >= 2
