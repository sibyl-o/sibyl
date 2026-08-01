"""Tests for scripts/sync_release_gate.py.

Covers the two pure functions first (parsing scripts/verify_release_criteria.sh's
fixed-width output, aggregating per-criterion PASS/FAIL/WARN/SKIP into one
rung-level status) — these need no gh CLI and no mocking. gh-touching sync
logic is covered in test_sync_release_gate_sync.py-style tests added in Task 4.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "sync_release_gate.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("sync_release_gate", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sync_release_gate"] = mod
    spec.loader.exec_module(mod)
    return mod


sync_release_gate = _load_module()

SAMPLE_OUTPUT = """\
M1   FAIL  no decision-look artifact on gmk — first pre-registered look 2026-08-19
M2   FAIL  control_1n frozen at 6 rows since 2026-07-16 (structurally unreachable)
M3   PASS  strategy_trials.py::current_n_trials wired
M4   FAIL  M4 is accruing toward its n>=100 window
M5   PASS  measurement-health status=pass
M6   WARN  pyproject at 1.0.1-dev, no cut yet
M7   PASS  C8/C10/C11 unchanged
M8   PASS  M8 satisfied same day via branch protection on the new sibyl-o org
M9   PASS  Status: Accepted
"""


def test_parse_criteria_output_parses_all_rows():
    results = sync_release_gate.parse_criteria_output(SAMPLE_OUTPUT)
    assert len(results) == 9
    assert results[0].gate == "M1"
    assert results[0].status == "FAIL"
    assert "2026-08-19" in results[0].detail
    assert results[2].gate == "M3"
    assert results[2].status == "PASS"


def test_parse_criteria_output_ignores_blank_lines():
    text = "M1   PASS  ok\n\nM2   PASS  ok\n"
    results = sync_release_gate.parse_criteria_output(text)
    assert len(results) == 2


def test_parse_criteria_output_ignores_non_matching_lines():
    text = "VERDICT: NOT READY — 3 gate(s) FAIL, 0 unverifiable\nM1   PASS  ok\n"
    results = sync_release_gate.parse_criteria_output(text)
    assert len(results) == 1
    assert results[0].gate == "M1"


def test_aggregate_gate_status_fail_wins():
    results = sync_release_gate.parse_criteria_output(SAMPLE_OUTPUT)
    assert sync_release_gate.aggregate_gate_status(results) == "FAIL"


def test_aggregate_gate_status_warn_when_no_fail():
    results = [
        sync_release_gate.CriterionResult("M1", "PASS", "ok"),
        sync_release_gate.CriterionResult("M2", "WARN", "caveat"),
    ]
    assert sync_release_gate.aggregate_gate_status(results) == "WARN"


def test_aggregate_gate_status_skip_when_no_fail_or_warn():
    results = [
        sync_release_gate.CriterionResult("M1", "PASS", "ok"),
        sync_release_gate.CriterionResult("M2", "SKIP", "gmk unreachable"),
    ]
    assert sync_release_gate.aggregate_gate_status(results) == "SKIP"


def test_aggregate_gate_status_pass_when_all_pass():
    results = [
        sync_release_gate.CriterionResult("M1", "PASS", "ok"),
        sync_release_gate.CriterionResult("M2", "PASS", "ok"),
    ]
    assert sync_release_gate.aggregate_gate_status(results) == "PASS"


def test_aggregate_gate_status_empty_is_pending():
    assert sync_release_gate.aggregate_gate_status([]) == "PENDING"
