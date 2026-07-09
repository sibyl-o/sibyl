"""Tests for the stale dispatch-draft escalation sweep (observe-only).

Canned gh runners only — no subprocess, no network. The contract under test:
staleness thresholding, scope-overlap detection (the #1204/#1208 shape),
marker-based comment dedup (fail-closed on comment-lookup failure), and
fail-soft on every gh error path.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sibyl.dispatch.draft_sweep import (
    COMMENT_MARKER,
    DISPATCH_HEAD_PREFIX,
    DraftPR,
    find_overlaps,
    list_dispatch_drafts,
    sweep_drafts,
)

NOW = datetime(2026, 7, 9, 13, 10, tzinfo=UTC)


def _pr_json(
    number: int,
    *,
    head: str | None = None,
    created: str = "2026-07-05T12:00:00Z",
    updated: str | None = None,
    files: list[str] | None = None,
    title: str = "fix(autopilot): bound something",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "headRefName": head or f"{DISPATCH_HEAD_PREFIX}{number}-2026-07-05",
        "url": f"https://github.com/x/y/pull/{number}",
        "createdAt": created,
        "updatedAt": updated if updated is not None else created,
        "files": [{"path": p} for p in (files or ["src/a.py"])],
    }


GREEN_CHECKS = [{"name": "lint", "bucket": "pass"}, {"name": "test", "bucket": "pass"}]
RED_CHECKS = [{"name": "lint", "bucket": "pass"}, {"name": "test", "bucket": "fail"}]


class _FakeGh:
    """Scripted gh runner: routes by subcommand, records calls."""

    def __init__(
        self,
        list_payload: list[dict[str, Any]] | None,
        *,
        comments_by_pr: dict[int, list[str]] | None = None,
        comments_lookup_fails: bool = False,
        comment_fails: bool = False,
        checks_by_pr: dict[int, list[dict[str, Any]]] | None = None,
        api_files_by_pr: dict[int, list[str]] | None = None,
        api_files_fails: bool = False,
    ) -> None:
        self.list_payload = list_payload
        self.comments_by_pr = comments_by_pr or {}
        self.comments_lookup_fails = comments_lookup_fails
        self.comment_fails = comment_fails
        self.checks_by_pr = checks_by_pr or {}
        # Full paginated file list served to `gh api .../pulls/N/files`.
        # Defaults to the `pr list` files payload when not overridden.
        self.api_files_by_pr = api_files_by_pr
        self.api_files_fails = api_files_fails
        self.calls: list[list[str]] = []

    def _default_api_files(self, pr: int) -> list[str]:
        for item in self.list_payload or []:
            if item.get("number") == pr:
                return [f["path"] for f in item.get("files", [])]
        return []

    def __call__(self, args: list[str]) -> tuple[int, str, str]:
        self.calls.append(args)
        if args[:2] == ["pr", "list"]:
            if self.list_payload is None:
                return 1, "", "boom"
            return 0, json.dumps(self.list_payload), ""
        if args[0] == "api" and "/files" in args[1]:
            if self.api_files_fails:
                return 1, "", "boom"
            pr = int(args[1].rsplit("/", 2)[-2])
            files = (
                self.api_files_by_pr.get(pr, [])
                if self.api_files_by_pr is not None
                else self._default_api_files(pr)
            )
            return 0, "\n".join(files) + ("\n" if files else ""), ""
        if args[:2] == ["pr", "checks"]:
            pr = int(args[2])
            return 0, json.dumps(self.checks_by_pr.get(pr, [])), ""
        if args[:2] == ["pr", "ready"]:
            return 0, "", ""
        if args[:2] == ["pr", "view"]:
            if self.comments_lookup_fails:
                return 1, "", "boom"
            pr = int(args[2])
            bodies = self.comments_by_pr.get(pr, [])
            return 0, json.dumps({"comments": [{"body": b} for b in bodies]}), ""
        if args[:2] == ["pr", "comment"]:
            if self.comment_fails:
                return 1, "", "boom"
            return 0, "", ""
        return 1, "", f"unexpected: {args}"

    def commented_prs(self) -> list[int]:
        return [int(c[2]) for c in self.calls if c[:2] == ["pr", "comment"]]

    def readied_prs(self) -> list[int]:
        return [int(c[2]) for c in self.calls if c[:2] == ["pr", "ready"]]


class TestListing:
    def test_filters_to_dispatch_head_prefix(self) -> None:
        gh = _FakeGh(
            [
                _pr_json(1),
                _pr_json(2, head="claude/some-feature-branch"),
            ]
        )
        drafts = list_dispatch_drafts(gh)
        assert drafts is not None
        assert [d.number for d in drafts] == [1]

    def test_gh_failure_returns_none(self) -> None:
        assert list_dispatch_drafts(_FakeGh(None)) is None

    def test_malformed_rows_skipped(self) -> None:
        gh = _FakeGh(
            [{"number": "not-an-int", "headRefName": f"{DISPATCH_HEAD_PREFIX}x"}, _pr_json(3)]
        )
        drafts = list_dispatch_drafts(gh)
        assert drafts is not None
        assert [d.number for d in drafts] == [3]


class TestOverlap:
    def test_shared_file_flags_pair(self) -> None:
        t = "2026-07-05T00:00:00Z"
        a = DraftPR(1, "a", "h1", "u1", t, t, ("src/x.py", "tests/t.py"))
        b = DraftPR(2, "b", "h2", "u2", t, t, ("src/x.py", "src/y.py"))
        c = DraftPR(3, "c", "h3", "u3", t, t, ("src/z.py",))
        overlaps = find_overlaps([a, b, c])
        assert overlaps == [{"pr_a": 1, "pr_b": 2, "shared_files": ["src/x.py"]}]

    def test_disjoint_drafts_no_overlap(self) -> None:
        t = "2026-07-05T00:00:00Z"
        a = DraftPR(1, "a", "h1", "u1", t, t, ("src/x.py",))
        b = DraftPR(2, "b", "h2", "u2", t, t, ("src/y.py",))
        assert find_overlaps([a, b]) == []


class TestStaleness:
    def test_age_boundary(self) -> None:
        d = DraftPR(1, "t", "h", "u", "2026-07-07T13:10:00Z", "2026-07-07T13:10:00Z", ())
        assert d.age_hours(now=NOW) == 48.0

    def test_unparseable_created_at_is_none(self) -> None:
        # None → the sweep treats it as STALE (visible), autoready refuses it.
        d = DraftPR(1, "t", "h", "u", "garbage", "garbage", ())
        assert d.age_hours(now=NOW) is None
        assert d.quiet_hours(now=NOW) is None

    def test_unparseable_created_at_escalated_never_autoreadied(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setenv("SIBYL_DRAFT_SWEEP_AUTOREADY", "1")
        gh = _FakeGh(
            [_pr_json(10, created="garbage", updated="garbage", files=["docs/note.md"])],
            checks_by_pr={10: GREEN_CHECKS},
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert record["stale"] == [10]  # visible despite the bad timestamp
        assert gh.readied_prs() == []  # but never actuated on unreadable evidence
        assert gh.commented_prs() == [10]


class TestSweep:
    def test_stale_draft_gets_one_marker_comment(self, tmp_path) -> None:
        gh = _FakeGh([_pr_json(10, created="2026-07-05T12:00:00Z")])
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert record["stale"] == [10]
        assert gh.commented_prs() == [10]
        # The comment body carries the dedup marker.
        comment_call = next(c for c in gh.calls if c[:2] == ["pr", "comment"])
        assert COMMENT_MARKER in comment_call[comment_call.index("--body") + 1]

    def test_marker_present_suppresses_comment(self, tmp_path) -> None:
        gh = _FakeGh(
            [_pr_json(10, created="2026-07-05T12:00:00Z")],
            comments_by_pr={10: [f"{COMMENT_MARKER}\nalready escalated"]},
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert record["stale"] == [10]
        assert gh.commented_prs() == []

    def test_comment_lookup_failure_fails_closed(self, tmp_path) -> None:
        # Cannot read comments → assume escalated → NO comment (never spam).
        gh = _FakeGh(
            [_pr_json(10, created="2026-07-05T12:00:00Z")],
            comments_lookup_fails=True,
        )
        sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.commented_prs() == []

    def test_fresh_draft_not_escalated(self, tmp_path) -> None:
        gh = _FakeGh([_pr_json(10, created="2026-07-09T01:00:00Z")])
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert record["stale"] == []
        assert gh.commented_prs() == []

    def test_overlap_reported_even_when_fresh(self, tmp_path) -> None:
        # The #1204/#1208 shape: overlap matters regardless of age.
        gh = _FakeGh(
            [
                _pr_json(10, created="2026-07-09T01:00:00Z", files=["src/loop.py"]),
                _pr_json(11, created="2026-07-09T02:00:00Z", files=["src/loop.py"]),
            ]
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert record["overlaps"] == [{"pr_a": 10, "pr_b": 11, "shared_files": ["src/loop.py"]}]

    def test_stale_overlapping_comment_names_partner(self, tmp_path) -> None:
        gh = _FakeGh(
            [
                _pr_json(10, created="2026-07-05T12:00:00Z", files=["src/loop.py"]),
                _pr_json(11, created="2026-07-06T12:00:00Z", files=["src/loop.py"]),
            ]
        )
        sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        comment_call = next(c for c in gh.calls if c[:2] == ["pr", "comment"] and c[2] == "10")
        body = comment_call[comment_call.index("--body") + 1]
        assert "#11" in body and "Shares changed files" in body

    def test_gh_list_failure_fails_soft(self, tmp_path) -> None:
        record = sweep_drafts(
            gh_runner=_FakeGh(None),
            now=NOW,
            artifact_path=tmp_path / "sweep.json",
        )
        assert record == {"error": "gh_list_failed"}

    def test_artifact_written_atomically(self, tmp_path) -> None:
        path = tmp_path / "sweep.json"
        gh = _FakeGh([_pr_json(10, created="2026-07-09T01:00:00Z")])
        sweep_drafts(
            gh_runner=gh, now=NOW, stale_hours=48.0, comment_enabled=False, artifact_path=path
        )
        data = json.loads(path.read_text())
        assert data["open_dispatch_drafts"][0]["number"] == 10
        assert not (tmp_path / "sweep.json.tmp").exists()

    def test_autoready_off_by_default(self, tmp_path, monkeypatch) -> None:
        # Default: even a stale, remote-green, safe-path draft is only escalated.
        monkeypatch.delenv("SIBYL_DRAFT_SWEEP_AUTOREADY", raising=False)
        gh = _FakeGh(
            [_pr_json(10, created="2026-07-05T12:00:00Z", files=["docs/note.md"])],
            checks_by_pr={10: GREEN_CHECKS},
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.readied_prs() == []
        assert record["autoreadied"] == []
        assert gh.commented_prs() == [10]

    def test_autoready_green_safepath_stale_draft(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_DRAFT_SWEEP_AUTOREADY", "1")
        gh = _FakeGh(
            [_pr_json(10, created="2026-07-05T12:00:00Z", files=["docs/note.md"])],
            checks_by_pr={10: GREEN_CHECKS},
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.readied_prs() == [10]
        assert record["autoreadied"] == [10]
        # Leaving draftdom: no escalation comment for the readied PR.
        assert gh.commented_prs() == []

    def test_autoready_refused_on_red_ci(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_DRAFT_SWEEP_AUTOREADY", "1")
        gh = _FakeGh(
            [_pr_json(10, created="2026-07-05T12:00:00Z", files=["docs/note.md"])],
            checks_by_pr={10: RED_CHECKS},
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.readied_prs() == []
        assert record["autoreadied"] == []
        assert gh.commented_prs() == [10]  # falls back to escalation

    def test_autoready_refused_on_non_safe_path(self, tmp_path, monkeypatch) -> None:
        # src code is never safe-path: a green stale src draft stays escalate-only
        # (#1204/#1208 would NOT have been auto-merged by this machinery).
        monkeypatch.setenv("SIBYL_DRAFT_SWEEP_AUTOREADY", "1")
        gh = _FakeGh(
            [
                _pr_json(
                    10,
                    created="2026-07-05T12:00:00Z",
                    files=["src/sibyl/autopilot/retrain_loop.py"],
                )
            ],
            checks_by_pr={10: GREEN_CHECKS},
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.readied_prs() == []
        assert record["autoreadied"] == []

    def test_autoready_refused_when_overlapping(self, tmp_path, monkeypatch) -> None:
        # Overlapping drafts need a human to adjudicate which survives — never
        # auto-ready either side.
        monkeypatch.setenv("SIBYL_DRAFT_SWEEP_AUTOREADY", "1")
        gh = _FakeGh(
            [
                _pr_json(10, created="2026-07-05T12:00:00Z", files=["docs/note.md"]),
                _pr_json(11, created="2026-07-05T13:00:00Z", files=["docs/note.md"]),
            ],
            checks_by_pr={10: GREEN_CHECKS, 11: GREEN_CHECKS},
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.readied_prs() == []
        assert record["autoreadied"] == []

    def test_autoready_refused_on_recent_activity(self, tmp_path, monkeypatch) -> None:
        # Created long ago (stale) but pushed/commented recently — someone is
        # working it (or our own escalation just landed): never ready mid-work.
        monkeypatch.setenv("SIBYL_DRAFT_SWEEP_AUTOREADY", "1")
        gh = _FakeGh(
            [
                _pr_json(
                    10,
                    created="2026-07-01T12:00:00Z",
                    updated="2026-07-09T12:00:00Z",
                    files=["docs/note.md"],
                )
            ],
            checks_by_pr={10: GREEN_CHECKS},
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.readied_prs() == []
        assert record["stale"] == [10]  # still escalated
        assert gh.commented_prs() == [10]

    def test_autoready_classifies_full_paginated_file_list(self, tmp_path, monkeypatch) -> None:
        # `pr list --json files` truncates ~100; an unsafe file hidden past the
        # window must still block auto-ready (panel finding). The listing shows
        # only a safe doc; the paginated api reveals the src file → refused.
        monkeypatch.setenv("SIBYL_DRAFT_SWEEP_AUTOREADY", "1")
        gh = _FakeGh(
            [_pr_json(10, created="2026-07-05T12:00:00Z", files=["docs/note.md"])],
            checks_by_pr={10: GREEN_CHECKS},
            api_files_by_pr={10: ["docs/note.md", "src/sibyl/execution/live_trader.py"]},
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.readied_prs() == []
        assert record["autoreadied"] == []

    def test_autoready_refused_when_file_refetch_fails(self, tmp_path, monkeypatch) -> None:
        # Fail-closed: cannot read the full file list → never actuate.
        monkeypatch.setenv("SIBYL_DRAFT_SWEEP_AUTOREADY", "1")
        gh = _FakeGh(
            [_pr_json(10, created="2026-07-05T12:00:00Z", files=["docs/note.md"])],
            checks_by_pr={10: GREEN_CHECKS},
            api_files_fails=True,
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.readied_prs() == []
        assert record["autoreadied"] == []

    def test_hundred_comments_assumed_escalated(self, tmp_path) -> None:
        # A full comments window may hide the marker off-page: assume escalated.
        gh = _FakeGh(
            [_pr_json(10, created="2026-07-05T12:00:00Z")],
            comments_by_pr={10: [f"chatter {i}" for i in range(100)]},
        )
        sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.commented_prs() == []

    def test_autoready_refused_on_no_check_evidence(self, tmp_path, monkeypatch) -> None:
        # Fail-closed: zero registered checks can never read as green.
        monkeypatch.setenv("SIBYL_DRAFT_SWEEP_AUTOREADY", "1")
        gh = _FakeGh(
            [_pr_json(10, created="2026-07-05T12:00:00Z", files=["docs/note.md"])],
            checks_by_pr={10: []},
        )
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=True,
            artifact_path=tmp_path / "sweep.json",
        )
        assert gh.readied_prs() == []
        assert record["autoreadied"] == []

    def test_comment_disabled_still_records(self, tmp_path) -> None:
        gh = _FakeGh([_pr_json(10, created="2026-07-05T12:00:00Z")])
        record = sweep_drafts(
            gh_runner=gh,
            now=NOW,
            stale_hours=48.0,
            comment_enabled=False,
            artifact_path=tmp_path / "sweep.json",
        )
        assert record["stale"] == [10]
        assert record["commented"] == []
        assert gh.commented_prs() == []
