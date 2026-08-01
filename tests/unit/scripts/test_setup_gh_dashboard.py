"""Tests for scripts/setup_gh_dashboard.py — one-time idempotent creation of
the 7 Milestones, the `release-gate` label, the 6 GH Projects (v2) with their
custom fields, and the 7 release-gate tracking issues.

Every gh-touching function here is idempotent by construction: check-then-act
for milestones/projects/fields (gh has no native "create if missing"), or
`--force` upsert for the label (gh label create IS idempotent given --force).
Tests assert the check-then-act branching, not real gh behavior.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "setup_gh_dashboard.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("setup_gh_dashboard", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


setup_gh_dashboard = _load_module()


def test_rungs_constant_matches_roadmap_ladder():
    assert setup_gh_dashboard.RUNGS == [
        "v1.1",
        "v1.2",
        "v1.3",
        "v1.4",
        "v1.5",
        "v2.0",
        "v3.0",
    ]


def test_ensure_milestone_returns_existing_without_creating(monkeypatch):
    calls = []

    def _fake_run_gh_json(args):
        calls.append(args)
        return [{"title": "v1.1", "number": 5}, {"title": "v1.2", "number": 6}]

    monkeypatch.setattr(setup_gh_dashboard.gh_lib, "run_gh_json", _fake_run_gh_json)
    result = setup_gh_dashboard.ensure_milestone("sibyl-o", "sibyl", "v1.1")
    assert result == {"title": "v1.1", "number": 5}
    # only the list call happened, no POST
    assert all(c[0:2] == ["api", "repos/sibyl-o/sibyl/milestones"] for c in calls)
    assert len(calls) == 1


def test_ensure_milestone_creates_when_missing(monkeypatch):
    list_call_count = [0]

    def _fake_run_gh_json(args):
        if "-X" not in args:
            list_call_count[0] += 1
            return []
        return {"title": "v1.3", "number": 7}

    monkeypatch.setattr(setup_gh_dashboard.gh_lib, "run_gh_json", _fake_run_gh_json)
    result = setup_gh_dashboard.ensure_milestone("sibyl-o", "sibyl", "v1.3")
    assert result == {"title": "v1.3", "number": 7}
    assert list_call_count[0] == 1


def test_ensure_label_uses_force_upsert(monkeypatch):
    calls = []
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib, "run_gh", lambda args, **k: calls.append(args) or ""
    )
    setup_gh_dashboard.ensure_label("sibyl-o", "sibyl")
    assert calls == [
        [
            "label",
            "create",
            "release-gate",
            "--repo",
            "sibyl-o/sibyl",
            "--color",
            "5319e7",
            "--description",
            "Release-ladder gate-status tracking issue (scripts/setup_gh_dashboard.py)",
            "--force",
        ]
    ]
