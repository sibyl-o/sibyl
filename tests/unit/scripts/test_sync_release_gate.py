"""Tests for scripts/sync_release_gate.py.

Covers the two pure functions first (parsing scripts/verify_release_criteria.sh's
fixed-width output, aggregating per-criterion PASS/FAIL/WARN/SKIP into one
rung-level status) — these need no gh CLI and no mocking. gh-touching sync
logic is covered in test_sync_release_gate_sync.py-style tests added in Task 4.
"""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest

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


_FAKE_PROJECT = {"number": 6, "id": "PVT_LADDER", "title": "Release Ladder"}
_FAKE_GATE_STATUS_FIELD = {
    "id": "F_GATE",
    "name": "Gate Status",
    "options": [
        {"id": "OPT_PASS", "name": "PASS"},
        {"id": "OPT_FAIL", "name": "FAIL"},
        {"id": "OPT_WARN", "name": "WARN"},
        {"id": "OPT_SKIP", "name": "SKIP"},
        {"id": "OPT_PENDING", "name": "PENDING"},
    ],
}
_FAKE_DETAIL_FIELD = {"id": "F_DETAIL", "name": "Criteria Detail"}
_FAKE_SYNCED_FIELD = {"id": "F_SYNCED", "name": "Last Synced"}
_FAKE_ITEM = {
    "id": "ITEM_V11",
    "title": "Release Gate: v1.1",
    "content": {"url": "https://github.com/sibyl-o/sibyl/issues/1621"},
}


def _patch_lookups(monkeypatch, item=_FAKE_ITEM):
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "find_project_by_title", lambda o, t: _FAKE_PROJECT
    )

    def _fake_find_field(owner, number, name):
        return {
            "Gate Status": _FAKE_GATE_STATUS_FIELD,
            "Criteria Detail": _FAKE_DETAIL_FIELD,
            "Last Synced": _FAKE_SYNCED_FIELD,
        }[name]

    monkeypatch.setattr(sync_release_gate.gh_lib, "find_field_by_name", _fake_find_field)
    monkeypatch.setattr(
        sync_release_gate.gh_lib,
        "find_item_by_content_title",
        lambda o, n, t: item,
    )


def test_sync_gate_status_dry_run_makes_no_gh_calls(monkeypatch):
    _patch_lookups(monkeypatch)
    calls = []
    monkeypatch.setattr(sync_release_gate.gh_lib, "run_gh", lambda *a, **k: calls.append(a) or "")
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "detail")]
    status = sync_release_gate.sync_gate_status(
        "sibyl-o", "Release Ladder", "v1.1", results, dry_run=True
    )
    assert status == "FAIL"
    assert calls == []


def test_sync_gate_status_missing_item_raises(monkeypatch):
    _patch_lookups(monkeypatch, item=None)
    with pytest.raises(sync_release_gate.RungNotFoundError):
        sync_release_gate.sync_gate_status(
            "sibyl-o", "Release Ladder", "v1.1", [], dry_run=False
        )


def test_sync_gate_status_calls_item_edit_for_each_field(monkeypatch):
    _patch_lookups(monkeypatch)
    calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda args, **k: calls.append(args) or ""
    )
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "no look yet")]
    sync_release_gate.sync_gate_status(
        "sibyl-o", "Release Ladder", "v1.1", results, dry_run=False
    )
    gate_status_call = [c for c in calls if "--single-select-option-id" in c]
    assert len(gate_status_call) == 1
    assert "OPT_FAIL" in gate_status_call[0]
    detail_call = [c for c in calls if "--field-id" in c and "F_DETAIL" in c]
    assert len(detail_call) == 1
    assert "--text" in detail_call[0]
    synced_call = [c for c in calls if "F_SYNCED" in c]
    assert len(synced_call) == 1
    assert "--date" in synced_call[0]
    comment_call = [c for c in calls if c[:2] == ["issue", "comment"]]
    assert len(comment_call) == 1
    assert comment_call[0][2] == "https://github.com/sibyl-o/sibyl/issues/1621"


def test_main_treats_empty_parse_as_skip_not_pending(monkeypatch, capsys):
    """If verify_release_criteria.sh crashes before emitting any M-rows,
    stdin is empty/garbage and parse_criteria_output returns []. main() must
    NOT let that fall through to aggregate_gate_status([]) == "PENDING" (that
    meaning is reserved for "no scorecard exists yet" per spec §6) — an empty
    parse on a rung that DOES have a scorecard (v1.1, the only one wired) is
    a sync failure and must report SKIP (spec §4's failure mode)."""
    _patch_lookups(monkeypatch)
    calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda args, **k: calls.append(args) or ""
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("not a valid table\n"))
    exit_code = sync_release_gate.main(["--rung", "v1.1"])
    assert exit_code == 0
    gate_status_call = next(c for c in calls if "--single-select-option-id" in c)
    assert "OPT_SKIP" in gate_status_call
    detail_call = next(c for c in calls if "F_DETAIL" in c)
    assert "no parseable criteria rows" in detail_call[detail_call.index("--text") + 1]
