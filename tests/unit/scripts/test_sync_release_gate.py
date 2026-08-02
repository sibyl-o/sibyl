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

# CAPTURED VERBATIM, not hand-written. Produced by:
#
#     scripts/verify_release_criteria.sh --v11 --no-remote 2>&1
#
# on 2026-08-01 (exit 1, VERDICT: NOT READY). The previous fixture was
# fabricated and contained a row `M7   PASS  C8/C10/C11 unchanged` that the
# script CANNOT emit — check_m7() (verify_release_criteria.sh:~679) delegates
# to check_c8/check_c10/check_c11, which `record` under their own C-labels.
# That fiction is exactly what hid the `M\d+`-only parser bug: three real rows
# were being dropped, so a C-row FAIL could never reach the dashboard and the
# board could show PASS while the script exited NOT READY. Real `--v11` output
# is ELEVEN rows: M1 M2 M3 M4 M5 M6 C8 C10 C11 M8 M9 — no literal M7 row.
# Header/rule/VERDICT lines are kept so the fixture also exercises the
# non-matching-line skip on genuine output.
SAMPLE_OUTPUT = """\
ADR-026 v1.1 readiness scorecard — 2026-08-01T18:48:49Z
──────────────────────────────────────────────────────────────────────
M1   SKIP  decision-look artifact check skipped (--no-remote)
M2   SKIP  sleeve-returns accrual check skipped (--no-remote)
M3   PASS  cumulative n_trials wired: migration 051 + current_n_trials -> global_deflated_sharpe -> generate_decision_look
M4   SKIP  live-secondary check skipped (--no-remote)
M5   SKIP  measurement-health check skipped (--no-remote)
M6   WARN  [Unreleased] non-empty (106 content lines); ≤1 [1.1.0] heading (release.sh-safe); pyproject 1.0.1-dev (satisfied at cut by release.sh, RELEASE.md §6)
C8   PASS  branch protection enforced on main
C10  FAIL  portal API drift (run scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard)
C11  SKIP  git fetch failed; cached origin/main 82c95760 may be stale (can't verify CI is green for the real tip)
M8   PASS  branch protection enabled on main (waiver struck)
M9   PASS  ADR-026 status: Accepted
──────────────────────────────────────────────────────────────────────
VERDICT: NOT READY — 1 gate(s) FAIL, 5 unverifiable
"""


# Also CAPTURED VERBATIM, from the fully-live invocation the workflow itself
# runs (gmk reachable, so the M1/M2/M4/M5 rows carry their real long details
# rather than "skipped (--no-remote)"):
#
#     scripts/verify_release_criteria.sh --v11 --remote gmk 2>&1
#
# on 2026-08-01 (exit 1, VERDICT: NOT READY). This is the realistic worst-case
# payload size — 1055 chars / 1065 UTF-8 bytes once rendered as a criteria
# table, i.e. ALREADY past the 1024-byte GH Projects TEXT column cap. Keep it
# as-is; shortening it would retire the _fit_text_field regression coverage.
LIVE_REMOTE_OUTPUT = """\
ADR-026 v1.1 readiness scorecard — 2026-08-01T18:56:35Z
──────────────────────────────────────────────────────────────────────
M1   FAIL  no decision-look artifact on gmk (/home/sibyl/sibyl/data/research/decision_look_*.json) — first pre-registered look 2026-08-19
M2   FAIL  accruing: control_1n=6/30 rows; members at floor: 0/11 (floor lifts ~2026-08-19)
M3   PASS  cumulative n_trials wired: migration 051 + current_n_trials -> global_deflated_sharpe -> generate_decision_look
M4   FAIL  pending: VERDICT: INSUFFICIENT_N (baseline=market) — live window still accruing (runbook §1: expected late Jul–Aug)
M5   SKIP  gmk measurement-health unreachable/unparseable
M6   WARN  [Unreleased] non-empty (106 content lines); ≤1 [1.1.0] heading (release.sh-safe); pyproject 1.0.1-dev (satisfied at cut by release.sh, RELEASE.md §6)
C8   PASS  branch protection enforced on main
C10  FAIL  portal API drift (run scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard)
C11  PASS  CI gating workflows green for main tip 82c95760 (integration job included; --full for a local run)
M8   PASS  branch protection enabled on main (waiver struck)
M9   PASS  ADR-026 status: Accepted
──────────────────────────────────────────────────────────────────────
VERDICT: NOT READY — 4 gate(s) FAIL, 1 unverifiable
"""


def test_parse_criteria_output_parses_all_rows():
    results = sync_release_gate.parse_criteria_output(SAMPLE_OUTPUT)
    assert len(results) == 11
    assert [r.gate for r in results] == [
        "M1",
        "M2",
        "M3",
        "M4",
        "M5",
        "M6",
        "C8",
        "C10",
        "C11",
        "M8",
        "M9",
    ]
    assert results[0].gate == "M1"
    assert results[0].status == "SKIP"
    assert "--no-remote" in results[0].detail
    assert results[2].gate == "M3"
    assert results[2].status == "PASS"


def test_parse_criteria_output_keeps_m7s_c_labelled_rows():
    """check_m7 emits C8/C10/C11, never a literal M7 row — an `M\\d+`-only
    regex silently dropped all three, so a C-row FAIL never reached the
    aggregate and the dashboard could read PASS while the script exited
    NOT READY. Guard the specific regression."""
    results = sync_release_gate.parse_criteria_output(SAMPLE_OUTPUT)
    c_rows = {r.gate: r for r in results if r.gate.startswith("C")}
    assert set(c_rows) == {"C8", "C10", "C11"}
    assert c_rows["C10"].status == "FAIL"
    # ... and that FAIL is the ONLY thing making the rung red.
    assert sync_release_gate.aggregate_gate_status(results) == "FAIL"
    without_c_rows = [r for r in results if not r.gate.startswith("C")]
    assert sync_release_gate.aggregate_gate_status(without_c_rows) != "FAIL"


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


def _patch_setters(monkeypatch):
    """monkeypatch the three gh_lib.set_item_* GraphQL setters, capturing
    each call's (project_id, item_id, field_id, value) as a tuple."""
    calls = {"single_select": [], "text": [], "date": []}
    monkeypatch.setattr(
        sync_release_gate.gh_lib,
        "set_item_single_select",
        lambda project_id, item_id, field_id, option_id: calls["single_select"].append(
            (project_id, item_id, field_id, option_id)
        ),
    )
    monkeypatch.setattr(
        sync_release_gate.gh_lib,
        "set_item_text",
        lambda project_id, item_id, field_id, text: calls["text"].append(
            (project_id, item_id, field_id, text)
        ),
    )
    monkeypatch.setattr(
        sync_release_gate.gh_lib,
        "set_item_date",
        lambda project_id, item_id, field_id, date: calls["date"].append(
            (project_id, item_id, field_id, date)
        ),
    )
    return calls


def test_sync_gate_status_dry_run_makes_no_gh_calls(monkeypatch):
    _patch_lookups(monkeypatch)
    setter_calls = _patch_setters(monkeypatch)
    run_gh_calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda *a, **k: run_gh_calls.append(a) or ""
    )
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "detail")]
    status = sync_release_gate.sync_gate_status(
        "sibyl-o", "Release Ladder", "v1.1", results, dry_run=True
    )
    assert status == "FAIL"
    assert run_gh_calls == []
    assert setter_calls == {"single_select": [], "text": [], "date": []}


def test_sync_gate_status_missing_item_raises(monkeypatch):
    _patch_lookups(monkeypatch, item=None)
    with pytest.raises(sync_release_gate.RungNotFoundError):
        sync_release_gate.sync_gate_status("sibyl-o", "Release Ladder", "v1.1", [], dry_run=False)


def test_sync_gate_status_missing_project_raises(monkeypatch):
    """The "project itself doesn't exist" half of `if project is None or item
    is None: raise RungNotFoundError` — a deleted/renamed Release Ladder
    project, distinct from "project exists, tracking issue doesn't"."""
    _patch_lookups(monkeypatch)
    monkeypatch.setattr(sync_release_gate.gh_lib, "find_project_by_title", lambda o, t: None)
    with pytest.raises(sync_release_gate.RungNotFoundError):
        sync_release_gate.sync_gate_status("sibyl-o", "Release Ladder", "v1.1", [], dry_run=False)


def test_sync_gate_status_calls_item_edit_for_each_field(monkeypatch):
    _patch_lookups(monkeypatch)
    setter_calls = _patch_setters(monkeypatch)
    comment_calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda args, **k: comment_calls.append(args) or ""
    )
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "no look yet")]
    sync_release_gate.sync_gate_status("sibyl-o", "Release Ladder", "v1.1", results, dry_run=False)
    assert len(setter_calls["single_select"]) == 1
    assert setter_calls["single_select"][0] == ("PVT_LADDER", "ITEM_V11", "F_GATE", "OPT_FAIL")
    assert len(setter_calls["text"]) == 1
    assert setter_calls["text"][0][:3] == ("PVT_LADDER", "ITEM_V11", "F_DETAIL")
    assert len(setter_calls["date"]) == 1
    assert setter_calls["date"][0][:3] == ("PVT_LADDER", "ITEM_V11", "F_SYNCED")
    comment_call = [c for c in comment_calls if c[:2] == ["issue", "comment"]]
    assert len(comment_call) == 1
    assert comment_call[0][2] == "https://github.com/sibyl-o/sibyl/issues/1621"


def _rows_from(text):
    return sync_release_gate.parse_criteria_output(text)


def test_fit_text_field_passes_short_tables_through_verbatim():
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "short")]
    detail = "M1  FAIL  short"
    assert sync_release_gate._fit_text_field(results, detail) == detail


def test_real_v11_table_exceeds_the_projects_text_cap():
    """Regression anchor for a bug the LIVE run found: a GH Projects v2 TEXT
    column rejects >1024 UTF-8 BYTES with an opaque `Column value must be a
    valid value for text column`. The genuine --v11 --remote gmk table is 1065
    bytes, so an unclipped write aborts the sync mid-flight — Gate Status
    written, Criteria Detail + Last Synced stale, no comment. Verified against
    the live API 2026-08-01 (1024 ASCII bytes OK / 1025 rejected; 341
    em-dashes = 1023 bytes OK / 342 = 1026 rejected → the cap counts bytes)."""
    results = _rows_from(LIVE_REMOTE_OUTPUT)
    detail = "\n".join(f"{r.gate}  {r.status}  {r.detail}" for r in results)
    assert len(detail.encode()) > sync_release_gate._TEXT_FIELD_MAX_BYTES
    fitted = sync_release_gate._fit_text_field(results, detail)
    assert len(fitted.encode()) <= sync_release_gate._TEXT_FIELD_MAX_BYTES


def test_fit_text_field_keeps_every_non_pass_row_verbatim():
    """Degrade in signal order: the red rows are the whole point of the board."""
    results = _rows_from(LIVE_REMOTE_OUTPUT)
    detail = "\n".join(f"{r.gate}  {r.status}  {r.detail}" for r in results)
    fitted = sync_release_gate._fit_text_field(results, detail)
    for row in results:
        if row.status != "PASS":
            assert f"{row.gate}  {row.status}  {row.detail}" in fitted


def test_fit_text_field_collapses_pass_rows_but_still_names_them():
    results = _rows_from(LIVE_REMOTE_OUTPUT)
    detail = "\n".join(f"{r.gate}  {r.status}  {r.detail}" for r in results)
    fitted = sync_release_gate._fit_text_field(results, detail)
    passed = [r.gate for r in results if r.status == "PASS"]
    assert passed  # fixture sanity
    assert f"PASS: {', '.join(passed)}" in fitted
    # ...and their (dropped) detail text really is gone, not just reordered.
    long_pass_detail = next(r.detail for r in results if r.status == "PASS" and len(r.detail) > 40)
    assert long_pass_detail not in fitted


def test_fit_text_field_hard_truncates_when_even_collapsing_is_not_enough():
    results = [sync_release_gate.CriterionResult(f"M{i}", "FAIL", "x" * 200) for i in range(1, 12)]
    detail = "\n".join(f"{r.gate}  {r.status}  {r.detail}" for r in results)
    fitted = sync_release_gate._fit_text_field(results, detail)
    assert len(fitted.encode()) <= sync_release_gate._TEXT_FIELD_MAX_BYTES
    assert sync_release_gate._TRUNCATION_MARKER in fitted


def test_fit_text_field_truncation_never_emits_invalid_utf8():
    """Byte-slicing a multi-byte table must not split a codepoint."""
    results = [sync_release_gate.CriterionResult(f"M{i}", "FAIL", "—" * 120) for i in range(1, 12)]
    detail = "\n".join(f"{r.gate}  {r.status}  {r.detail}" for r in results)
    fitted = sync_release_gate._fit_text_field(results, detail)
    assert len(fitted.encode()) <= sync_release_gate._TEXT_FIELD_MAX_BYTES
    fitted.encode().decode()  # raises UnicodeDecodeError if a codepoint was split


def test_sync_gate_status_writes_the_clipped_text_not_the_full_table(monkeypatch):
    """The field gets the clipped rendering; the comment gets the full one."""
    _patch_lookups(monkeypatch)
    setter_calls = _patch_setters(monkeypatch)
    comment_calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda args, **k: comment_calls.append(args) or ""
    )
    results = _rows_from(LIVE_REMOTE_OUTPUT)
    sync_release_gate.sync_gate_status("sibyl-o", "Release Ladder", "v1.1", results, dry_run=False)
    written = setter_calls["text"][0][3]
    assert len(written.encode()) <= sync_release_gate._TEXT_FIELD_MAX_BYTES
    comment_call = next(c for c in comment_calls if c[:2] == ["issue", "comment"])
    body = comment_call[comment_call.index("--body") + 1]
    # The comment is NOT clipped — every row's full detail survives there.
    for row in results:
        assert row.detail in body


def test_sync_gate_status_skips_comment_when_nothing_changed(monkeypatch):
    """Flood control: the nightly cron + push triggers re-run this sync many
    times between real gate flips. Fields still get refreshed every run (Last
    Synced must move, or a broken sync looks like a fresh green), but the
    ADDITIVE issue comment is history — posting an identical one daily buries
    the one comment that matters."""
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "no look yet")]
    detail = "M1  FAIL  no look yet"
    unchanged_item = dict(_FAKE_ITEM, **{"gate Status": "FAIL", "criteria Detail": detail})
    _patch_lookups(monkeypatch, item=unchanged_item)
    setter_calls = _patch_setters(monkeypatch)
    comment_calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda args, **k: comment_calls.append(args) or ""
    )
    sync_release_gate.sync_gate_status("sibyl-o", "Release Ladder", "v1.1", results, dry_run=False)
    assert [c for c in comment_calls if c[:2] == ["issue", "comment"]] == []
    # ...but all three fields were still written.
    assert len(setter_calls["single_select"]) == 1
    assert len(setter_calls["text"]) == 1
    assert len(setter_calls["date"]) == 1


def test_sync_gate_status_comments_when_status_flips(monkeypatch):
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "no look yet")]
    was_passing = dict(
        _FAKE_ITEM, **{"gate Status": "PASS", "criteria Detail": "M1  FAIL  no look yet"}
    )
    _patch_lookups(monkeypatch, item=was_passing)
    _patch_setters(monkeypatch)
    comment_calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda args, **k: comment_calls.append(args) or ""
    )
    sync_release_gate.sync_gate_status("sibyl-o", "Release Ladder", "v1.1", results, dry_run=False)
    assert len([c for c in comment_calls if c[:2] == ["issue", "comment"]]) == 1


def test_sync_gate_status_comments_when_detail_changes(monkeypatch):
    """Same aggregate status, different underlying criteria — e.g. one gate
    flips FAIL→PASS while another flips PASS→FAIL. Aggregating alone would
    hide that; the detail comparison catches it."""
    results = [sync_release_gate.CriterionResult("C10", "FAIL", "portal API drift")]
    stale = dict(_FAKE_ITEM, **{"gate Status": "FAIL", "criteria Detail": "M1  FAIL  no look yet"})
    _patch_lookups(monkeypatch, item=stale)
    _patch_setters(monkeypatch)
    comment_calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda args, **k: comment_calls.append(args) or ""
    )
    sync_release_gate.sync_gate_status("sibyl-o", "Release Ladder", "v1.1", results, dry_run=False)
    assert len([c for c in comment_calls if c[:2] == ["issue", "comment"]]) == 1


def test_sync_gate_status_comments_when_current_value_unreadable(monkeypatch):
    """Fails OPEN: if the current field value can't be read (never set, or gh
    changed its JSON key transform), post the comment. Cost of being wrong is
    one redundant comment, never a swallowed gate flip."""
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "no look yet")]
    _patch_lookups(monkeypatch, item=_FAKE_ITEM)  # no field values at all
    _patch_setters(monkeypatch)
    comment_calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda args, **k: comment_calls.append(args) or ""
    )
    sync_release_gate.sync_gate_status("sibyl-o", "Release Ladder", "v1.1", results, dry_run=False)
    assert len([c for c in comment_calls if c[:2] == ["issue", "comment"]]) == 1


def test_sync_gate_status_missing_field_raises_lookup_error(monkeypatch):
    _patch_lookups(monkeypatch)
    monkeypatch.setattr(sync_release_gate.gh_lib, "find_field_by_name", lambda o, n, name: None)
    monkeypatch.setattr(sync_release_gate.gh_lib, "run_gh", lambda *a, **k: "")
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "x")]
    with pytest.raises(sync_release_gate.gh_lib.GhLookupError):
        sync_release_gate.sync_gate_status(
            "sibyl-o", "Release Ladder", "v1.1", results, dry_run=False
        )


def test_sync_gate_status_missing_option_raises_lookup_error(monkeypatch):
    """A Gate Status field created without the PENDING/SKIP option would have
    raised a bare StopIteration mid-sync."""
    _patch_lookups(monkeypatch)
    truncated = {
        "id": "F_GATE",
        "name": "Gate Status",
        "options": [{"id": "OPT_PASS", "name": "PASS"}],
    }

    def _fake_find_field(owner, number, name):
        return {
            "Gate Status": truncated,
            "Criteria Detail": _FAKE_DETAIL_FIELD,
            "Last Synced": _FAKE_SYNCED_FIELD,
        }[name]

    monkeypatch.setattr(sync_release_gate.gh_lib, "find_field_by_name", _fake_find_field)
    monkeypatch.setattr(sync_release_gate.gh_lib, "run_gh", lambda *a, **k: "")
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "x")]
    with pytest.raises(sync_release_gate.gh_lib.GhLookupError):
        sync_release_gate.sync_gate_status(
            "sibyl-o", "Release Ladder", "v1.1", results, dry_run=False
        )


def test_main_returns_2_on_lookup_error(monkeypatch, capsys):
    _patch_lookups(monkeypatch)
    monkeypatch.setattr(sync_release_gate.gh_lib, "find_field_by_name", lambda o, n, name: None)
    monkeypatch.setattr(sync_release_gate.gh_lib, "run_gh", lambda *a, **k: "")
    monkeypatch.setattr("sys.stdin", io.StringIO("M1   PASS  ok\n"))
    assert sync_release_gate.main(["--rung", "v1.1"]) == 2
    assert "not found" in capsys.readouterr().err


def test_main_treats_empty_parse_as_skip_not_pending(monkeypatch, capsys):
    """If verify_release_criteria.sh crashes before emitting any M-rows,
    stdin is empty/garbage and parse_criteria_output returns []. main() must
    NOT let that fall through to aggregate_gate_status([]) == "PENDING" (that
    meaning is reserved for "no scorecard exists yet" per spec §6) — an empty
    parse on a rung that DOES have a scorecard (v1.1, the only one wired) is
    a sync failure and must report SKIP (spec §4's failure mode)."""
    _patch_lookups(monkeypatch)
    setter_calls = _patch_setters(monkeypatch)
    monkeypatch.setattr(sync_release_gate.gh_lib, "run_gh", lambda args, **k: "")
    monkeypatch.setattr("sys.stdin", io.StringIO("not a valid table\n"))
    exit_code = sync_release_gate.main(["--rung", "v1.1"])
    assert exit_code == 0
    assert setter_calls["single_select"][0][3] == "OPT_SKIP"
    assert "no parseable criteria rows" in setter_calls["text"][0][3]
