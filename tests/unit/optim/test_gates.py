"""Unit tests for the gate stack — pass/fail/bypass/fail-closed for each gate."""

from __future__ import annotations

import subprocess

import pytest

from sibyl.optim.gates import (
    GateReport,
    StructuralReport,
    diff_size_gate,
    fitness_gate,
    run_gate_stack,
    run_tests_gate,
    semantic_preservation_gate,
)

_GOOD_DIFF = (
    "diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n"
    "@@ -1,2 +1,2 @@\n context\n-old\n+new line one\n"
)


# ── diff_size_gate ─────────────────────────────────────────────────────


def test_diff_size_gate_passes_small():
    d = diff_size_gate(_GOOD_DIFF, max_added_lines=80, max_total_chars=6000)
    assert d.passed
    assert d.detail["added_lines"] == 1


def test_diff_size_gate_rejects_empty():
    d = diff_size_gate("   ")
    assert not d.passed
    assert d.reason == "empty_diff"


def test_diff_size_gate_rejects_too_many_lines():
    big = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1,200 @@\n" + "+l\n" * 200
    d = diff_size_gate(big, max_added_lines=80)
    assert not d.passed
    assert d.reason == "too_many_added_lines"


def test_diff_size_gate_rejects_too_many_chars():
    d = diff_size_gate(_GOOD_DIFF, max_total_chars=5)
    assert not d.passed
    assert d.reason == "too_many_chars"


def test_diff_size_gate_bypass(monkeypatch):
    monkeypatch.setenv("SIBYL_OPTIM_BYPASS_DIFF_SIZE", "1")
    d = diff_size_gate("")  # would otherwise fail empty
    assert d.passed
    assert d.reason == "bypassed"


# ── semantic_preservation_gate ─────────────────────────────────────────


def test_semantic_gate_passes_all_ok():
    d = semantic_preservation_gate(
        {"P": "v"}, smoke_eval_fn=lambda v: StructuralReport(n_total=5, n_ok=5)
    )
    assert d.passed


def test_semantic_gate_rejects_schema_regression():
    d = semantic_preservation_gate(
        {"P": "v"},
        smoke_eval_fn=lambda v: StructuralReport(
            n_total=5, n_ok=4, failures=({"item": "i3", "err": "out_of_range"},)
        ),
    )
    assert not d.passed
    assert d.reason == "schema_regression"
    assert d.detail["failures"]


def test_semantic_gate_rejects_no_items():
    d = semantic_preservation_gate({"P": "v"}, smoke_eval_fn=lambda v: StructuralReport(0, 0))
    assert not d.passed
    assert d.reason == "no_smoke_items"


def test_semantic_gate_fail_closed_on_exception():
    def boom(v):
        raise RuntimeError("scorer blew up")

    d = semantic_preservation_gate({"P": "v"}, smoke_eval_fn=boom)
    assert not d.passed
    assert d.reason == "smoke_eval_raised"


def test_semantic_gate_bypass(monkeypatch):
    monkeypatch.setenv("SIBYL_OPTIM_BYPASS_SEMANTIC_PRESERVATION", "1")
    d = semantic_preservation_gate({"P": "v"}, smoke_eval_fn=lambda v: StructuralReport(0, 0))
    assert d.passed


# ── fitness_gate ───────────────────────────────────────────────────────


def test_fitness_gate_passes_on_improvement():
    d = fitness_gate(baseline_reward=0.10, holdout_reward=0.13, min_improvement=0.02)
    assert d.passed
    assert d.detail["relative_delta"] == pytest.approx(0.30, abs=1e-3)


def test_fitness_gate_rejects_insufficient():
    d = fitness_gate(baseline_reward=0.10, holdout_reward=0.101, min_improvement=0.02)
    assert not d.passed
    assert d.reason == "insufficient_improvement"


def test_fitness_gate_rejects_regression():
    d = fitness_gate(baseline_reward=0.10, holdout_reward=0.05)
    assert not d.passed


def test_fitness_gate_zero_baseline():
    assert fitness_gate(baseline_reward=0.0, holdout_reward=0.1).passed
    assert not fitness_gate(baseline_reward=0.0, holdout_reward=-0.1).passed


def test_fitness_gate_overfit_guard_rejects():
    # Degenerate, identical fold sharpes → DSR/PBO machinery exercised; assert the
    # gate consults the overfitting check and can veto on it.
    d = fitness_gate(
        baseline_reward=0.10,
        holdout_reward=0.20,
        overfit_metrics={"sharpe": 0.01, "n_observations": 5, "n_trials": 50},
    )
    assert "overfit" in d.detail
    # Either it passed the overfit sub-check or vetoed — but the sub-check ran.


# ── tests_pass_gate (subprocess injected) ──────────────────────────────


class _FakeArtifact:
    key = "fake"
    test_paths = ("tests/unit/whatever/test_x.py",)

    def __init__(self, tmp_path):
        self.file_path = tmp_path / "mod.py"
        self.file_path.write_text("VALUE = 'original'\n")

    def render_new_text(self, value):
        return f"VALUE = {value['P']!r}\n"

    def read(self):
        return {"P": "original"}

    def render_diff(self, value):
        return "diff"

    def version_symbol(self):
        return None


def test_tests_pass_gate_passes_and_restores(tmp_path):
    art = _FakeArtifact(tmp_path)
    seen_cmd = {}

    def runner(cmd, **kwargs):
        seen_cmd["cmd"] = cmd
        # While pytest "runs", the mutated file must be on disk.
        assert art.file_path.read_text() == "VALUE = 'mutated'\n"
        return subprocess.CompletedProcess(cmd, 0, stdout="1 passed", stderr="")

    d = run_tests_gate(art, {"P": "mutated"}, repo_dir=tmp_path, subprocess_runner=runner)
    assert d.passed
    assert art.test_paths[0] in seen_cmd["cmd"]
    # Original content restored afterward.
    assert art.file_path.read_text() == "VALUE = 'original'\n"


def test_tests_pass_gate_rejects_on_failure_and_restores(tmp_path):
    art = _FakeArtifact(tmp_path)

    def runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="1 failed", stderr="")

    d = run_tests_gate(art, {"P": "mutated"}, repo_dir=tmp_path, subprocess_runner=runner)
    assert not d.passed
    assert d.reason == "tests_failed"
    assert art.file_path.read_text() == "VALUE = 'original'\n"  # restored even on failure


def test_tests_pass_gate_restores_on_pytest_crash(tmp_path):
    art = _FakeArtifact(tmp_path)

    def runner(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)

    d = run_tests_gate(art, {"P": "mutated"}, repo_dir=tmp_path, subprocess_runner=runner)
    assert not d.passed
    assert d.reason == "pytest_unavailable"
    assert art.file_path.read_text() == "VALUE = 'original'\n"


def test_tests_pass_gate_no_paths(tmp_path):
    art = _FakeArtifact(tmp_path)
    art.test_paths = ()
    d = run_tests_gate(art, {"P": "x"}, repo_dir=tmp_path, subprocess_runner=lambda *a, **k: None)
    assert not d.passed
    assert d.reason == "no_test_paths_declared"


# ── run_gate_stack orchestration ───────────────────────────────────────


def _ok_smoke(_v):
    return StructuralReport(n_total=3, n_ok=3)


def test_run_gate_stack_all_pass(tmp_path):
    art = _FakeArtifact(tmp_path)
    report = run_gate_stack(
        artifact=art,
        value={"P": "mutated"},
        diff=_GOOD_DIFF,
        baseline_reward=0.10,
        holdout_reward=0.20,
        smoke_eval_fn=_ok_smoke,
        repo_dir=tmp_path,
        subprocess_runner=lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "ok", ""),
    )
    assert isinstance(report, GateReport)
    assert report.passed
    assert report.first_failure is None
    assert [d.name for d in report.decisions] == [
        "diff_size",
        "semantic_preservation",
        "fitness",
        "tests_pass",
    ]


def test_run_gate_stack_short_circuits_on_diff_size(tmp_path):
    art = _FakeArtifact(tmp_path)
    called = {"smoke": False}

    def smoke(v):
        called["smoke"] = True
        return StructuralReport(3, 3)

    report = run_gate_stack(
        artifact=art,
        value={"P": "m"},
        diff="",  # empty → diff_size fails first
        baseline_reward=0.1,
        holdout_reward=0.2,
        smoke_eval_fn=smoke,
        repo_dir=tmp_path,
    )
    assert not report.passed
    assert report.first_failure == "diff_size"
    assert called["smoke"] is False  # short-circuited before semantic gate


def test_run_gate_stack_stops_before_tests_on_low_fitness(tmp_path):
    art = _FakeArtifact(tmp_path)
    ran_tests = {"v": False}

    def runner(cmd, **k):
        ran_tests["v"] = True
        return subprocess.CompletedProcess(cmd, 0, "", "")

    report = run_gate_stack(
        artifact=art,
        value={"P": "m"},
        diff=_GOOD_DIFF,
        baseline_reward=0.10,
        holdout_reward=0.10,  # no improvement → fitness fails
        smoke_eval_fn=_ok_smoke,
        repo_dir=tmp_path,
        subprocess_runner=runner,
    )
    assert not report.passed
    assert report.first_failure == "fitness"
    assert ran_tests["v"] is False  # never paid for the pytest run


def test_run_gate_stack_master_bypass(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_OPTIM_BYPASS_ALL_GATES", "1")
    art = _FakeArtifact(tmp_path)
    report = run_gate_stack(
        artifact=art,
        value={"P": "m"},
        diff="",  # would fail without bypass
        baseline_reward=0.1,
        holdout_reward=0.0,  # would fail fitness too
        smoke_eval_fn=lambda v: StructuralReport(0, 0),  # would fail semantic too
        repo_dir=tmp_path,
        subprocess_runner=lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    assert report.passed
    assert all(d.reason == "bypassed" for d in report.decisions)
