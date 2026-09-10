"""``sibyl dispatch seed`` — committed plan file → pilot-classed queue rows.

Parse is pure and tested on an inline plan; seeding is tested against an
in-memory fake queue (idempotency on ``(source_sha, task_index)``, the
``plan_superseded`` cancel, dry-run); the committed-artifact contract is
tested against a REAL throwaway git repository (dirty / staged / untracked /
wrong-path refusals); and the CLI is driven through Typer's runner.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from sibyl.dispatch.plan_seed import (
    PILOT_CLASS_CHOICES,
    SUPERSEDED_REASON,
    NotCommittedError,
    PlanTask,
    build_brief,
    is_plan_path,
    parse_plan,
    require_committed,
    seed_plan,
    seed_plan_file,
)

PLAN = """\
# Plan — do the thing

**Goal:** ship it.

## Global Constraints

- **PG is source-of-truth.** No `gh` calls.
- Commit style: simple messages.

```
- [ ] this is inside a fence and must be ignored
```

## Tasks

- [x] **Task 0: already done**
- [ ] **Task 1: write the failing test**
  - [ ] nested sub-step counts as its own line
* [ ] star bullets count too
- [ ]    trailing spaces trimmed

## Notes

- [ ] a task after another heading still counts
"""


class TestParsePlan:
    def test_unchecked_tasks_only_outside_fences(self) -> None:
        parsed = parse_plan(PLAN)
        assert [t.text for t in parsed.tasks] == [
            "**Task 1: write the failing test**",
            "nested sub-step counts as its own line",
            "star bullets count too",
            "trailing spaces trimmed",
            "a task after another heading still counts",
        ]
        assert [t.index for t in parsed.tasks] == [0, 1, 2, 3, 4]
        # line numbers are 1-based positions in the file
        assert parsed.tasks[0].line_no == 17

    def test_global_constraints_block_runs_to_next_heading(self) -> None:
        parsed = parse_plan(PLAN)
        assert parsed.global_constraints is not None
        assert parsed.global_constraints.startswith("- **PG is source-of-truth.**")
        assert "Commit style" in parsed.global_constraints
        assert "inside a fence" in parsed.global_constraints  # fences inside the block are kept
        assert "## Tasks" not in parsed.global_constraints

    def test_no_constraints_is_none(self) -> None:
        assert parse_plan("# x\n\n- [ ] a\n").global_constraints is None

    def test_empty_plan(self) -> None:
        parsed = parse_plan("# nothing here\n")
        assert parsed.tasks == ()


class TestPlanPath:
    @pytest.mark.parametrize(
        ("rel", "ok"),
        [
            ("docs/superpowers/plans/2026-09-10-x.md", True),
            (".claude/handoff/2026-09-09/master_plan.md", True),
            ("docs/superpowers/plans/nested/x.md", True),
            ("docs/superpowers/specs/x.md", False),
            (".claude/handoff/2026-09-09/proposal.md", False),
            ("TODOS.md", False),
            ("docs/superpowers/plans/../../x.md", False),
            ("docs/superpowers/plans/x.txt", False),
        ],
    )
    def test_allowlist(self, rel, ok) -> None:
        assert is_plan_path(rel) is ok


class TestBuildBrief:
    def test_brief_points_at_plan_and_carries_constraints(self) -> None:
        brief = build_brief(
            "docs/superpowers/plans/p.md", PlanTask(index=2, line_no=40, text="do X"), "- rule"
        )
        assert "Plan task 2" in brief
        assert "`docs/superpowers/plans/p.md` (line 40)" in brief
        assert "Task: do X" in brief
        assert "Global Constraints (from the plan):" in brief and "- rule" in brief

    def test_brief_without_constraints(self) -> None:
        brief = build_brief("p.md", PlanTask(index=0, line_no=1, text="do X"), None)
        assert "Global Constraints" not in brief


# ---------- in-memory queue -------------------------------------------


class FakeQueue:
    def __init__(self, rows=None) -> None:
        self.rows = list(rows or [])
        self.enqueued: list[dict] = []
        self.cancelled: list[tuple[int, str | None]] = []
        self._next = 100

    def list_by_source(self, source):
        return [r for r in self.rows if r.payload.get("source") == source]

    def enqueue(self, *, parent_session, subtask_brief, payload=None, priority=5):
        self._next += 1
        row = SimpleNamespace(
            dispatch_id=self._next,
            parent_session=parent_session,
            subtask_brief=subtask_brief,
            payload=dict(payload or {}),
            status="queued",
            priority=priority,
        )
        self.rows.append(row)
        self.enqueued.append({"id": self._next, "payload": row.payload, "brief": subtask_brief})
        return self._next

    def cancel(self, dispatch_id, *, reason=None):
        self.cancelled.append((dispatch_id, reason))
        for r in self.rows:
            if r.dispatch_id == dispatch_id:
                r.status = "cancelled"


SRC = "docs/superpowers/plans/p.md"
NOW = datetime(2026, 9, 10, 13, 0, tzinfo=UTC)


class TestSeedPlan:
    def test_seeds_one_row_per_task_with_full_payload(self) -> None:
        fq = FakeQueue()
        parsed = parse_plan(PLAN)
        res = seed_plan(
            source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq, now=NOW
        )
        assert res.n_tasks == 5 and len(res.enqueued) == 5
        p0 = fq.enqueued[0]["payload"]
        assert p0 == {
            "source": SRC,
            "source_sha": "aaa",
            "task_index": 0,
            "line_no": 17,
            "class": "docs",
            "seeded_at": NOW.isoformat(),
            "acked_at": NOW.isoformat(),
        }
        assert fq.rows[0].parent_session == f"seed:{SRC}"
        assert "Global Constraints" in fq.enqueued[0]["brief"]

    def test_rerun_is_idempotent(self) -> None:
        fq = FakeQueue()
        parsed = parse_plan(PLAN)
        seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        res = seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        assert res.enqueued == []
        assert res.skipped_existing == [0, 1, 2, 3, 4]
        assert res.superseded == [] and fq.cancelled == []
        assert len(fq.rows) == 5

    def test_completed_rows_of_same_sha_are_not_reseeded(self) -> None:
        fq = FakeQueue()
        parsed = parse_plan(PLAN)
        seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        fq.rows[0].status = "completed"
        res = seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        assert res.enqueued == [] and 0 in res.skipped_existing

    def test_new_sha_supersedes_queued_rows_only(self) -> None:
        fq = FakeQueue()
        parsed = parse_plan(PLAN)
        seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        ids = [r.dispatch_id for r in fq.rows]
        fq.rows[1].status = "completed"  # terminal — left alone
        res = seed_plan(source=SRC, source_sha="bbb", parsed=parsed, task_class="docs", queue=fq)
        assert len(res.enqueued) == 5
        assert sorted(res.superseded) == sorted(i for i in ids if i != ids[1])
        assert all(reason == SUPERSEDED_REASON for _, reason in fq.cancelled)
        assert fq.rows[1].status == "completed"

    @pytest.mark.parametrize("status", ["claimed", "in_progress"])
    def test_in_flight_row_survives_supersession_and_is_listed(self, status) -> None:
        """Panel R1: a worker has no cancellation channel. Cancelling the row
        it is running only guarantees its `complete()` raises and orphans the
        PR — so the row is LEFT ALONE and reported instead."""
        fq = FakeQueue()
        parsed = parse_plan(PLAN)
        seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        ids = [r.dispatch_id for r in fq.rows]
        fq.rows[2].status = status
        res = seed_plan(source=SRC, source_sha="bbb", parsed=parsed, task_class="docs", queue=fq)
        assert res.in_flight == [ids[2]]
        assert ids[2] not in res.superseded
        assert ids[2] not in [cid for cid, _ in fq.cancelled]
        assert fq.rows[2].status == status  # untouched
        assert sorted(res.superseded) == sorted(i for i in ids if i != ids[2])
        assert res.as_dict()["in_flight"] == [ids[2]]

    def test_dry_run_writes_nothing(self) -> None:
        fq = FakeQueue()
        parsed = parse_plan(PLAN)
        seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        res = seed_plan(
            source=SRC, source_sha="bbb", parsed=parsed, task_class="docs", queue=fq, dry_run=True
        )
        assert res.dry_run and res.enqueued == [-1] * 5
        assert len(res.superseded) == 5 and fq.cancelled == []  # reported, not done
        assert len(fq.rows) == 5

    def test_invalid_class_rejected(self) -> None:
        with pytest.raises(ValueError, match="class must be one of"):
            seed_plan(
                source=SRC,
                source_sha="aaa",
                parsed=parse_plan(PLAN),
                task_class="ops",
                queue=FakeQueue(),
            )

    def test_ops_is_not_a_seedable_class(self) -> None:
        assert "ops" not in PILOT_CLASS_CHOICES
        assert PILOT_CLASS_CHOICES == ("docs", "tests", "lint", "code")


# ---------- committed-artifact contract against a real git repo ------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "docs/superpowers/plans").mkdir(parents=True)
    _git_init = ["init", "-q", "-b", "main"]
    subprocess.run(["git", "-C", str(root), *_git_init], check=True, capture_output=True)
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "docs/superpowers/plans/p.md").write_text(PLAN, encoding="utf-8")
    (root / "docs/notes.md").write_text("- [ ] not a plan path\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "plan")
    return root


class TestRequireCommitted:
    def test_clean_committed_returns_blob_sha(self, repo: Path) -> None:
        sha = require_committed(repo, SRC)
        assert sha == _git(repo, "rev-parse", f"HEAD:{SRC}")
        assert len(sha) == 40

    def test_dirty_worktree_refused(self, repo: Path) -> None:
        (repo / SRC).write_text(PLAN + "\n- [ ] new\n", encoding="utf-8")
        with pytest.raises(NotCommittedError, match="uncommitted changes"):
            require_committed(repo, SRC)

    def test_staged_but_uncommitted_refused(self, repo: Path) -> None:
        (repo / SRC).write_text(PLAN + "\n- [ ] new\n", encoding="utf-8")
        _git(repo, "add", SRC)
        with pytest.raises(NotCommittedError, match="uncommitted changes"):
            require_committed(repo, SRC)

    def test_untracked_refused(self, repo: Path) -> None:
        (repo / "docs/superpowers/plans/new.md").write_text("- [ ] x\n", encoding="utf-8")
        with pytest.raises(NotCommittedError, match="not tracked"):
            require_committed(repo, "docs/superpowers/plans/new.md")


class TestSeedPlanFile:
    def test_end_to_end_records_blob_sha(self, repo: Path) -> None:
        fq = FakeQueue()
        res = seed_plan_file(repo / SRC, task_class="tests", queue=fq)
        assert res.source == SRC
        assert res.source_sha == _git(repo, "rev-parse", f"HEAD:{SRC}")
        assert len(res.enqueued) == 5
        assert all(r.payload["class"] == "tests" for r in fq.rows)

    def test_edit_then_commit_supersedes(self, repo: Path) -> None:
        fq = FakeQueue()
        first = seed_plan_file(repo / SRC, task_class="docs", queue=fq)
        (repo / SRC).write_text(PLAN.replace("star bullets", "STAR bullets"), encoding="utf-8")
        _git(repo, "commit", "-q", "-am", "edit plan")
        second = seed_plan_file(repo / SRC, task_class="docs", queue=fq)
        assert second.source_sha != first.source_sha
        assert sorted(second.superseded) == sorted(first.enqueued)
        assert len(second.enqueued) == 5

    def test_wrong_path_refused(self, repo: Path) -> None:
        with pytest.raises(ValueError, match="not a seedable plan path"):
            seed_plan_file(repo / "docs/notes.md", task_class="docs", queue=FakeQueue())

    def test_missing_file_refused(self, repo: Path) -> None:
        with pytest.raises(ValueError, match="not a file"):
            seed_plan_file(
                repo / "docs/superpowers/plans/nope.md", task_class="docs", queue=FakeQueue()
            )


# ---------- CLI ---------------------------------------------------------


class TestSeedCli:
    def _invoke(self, args, fq):
        from sibyl.cli import app

        with patch("sibyl.dispatch.queue.DispatchQueue", return_value=fq):
            return CliRunner().invoke(app, ["dispatch", "seed", *args])

    def test_seed_json(self, repo: Path) -> None:
        fq = FakeQueue()
        res = self._invoke(["--plan", str(repo / SRC), "--class", "docs", "--json"], fq)
        assert res.exit_code == 0, res.output
        out = json.loads(res.stdout.strip().splitlines()[-1])
        assert out["source"] == SRC and out["class"] == "docs"
        assert len(out["enqueued"]) == 5 and out["dry_run"] is False

    def test_seed_human_output_and_idempotent_rerun(self, repo: Path) -> None:
        fq = FakeQueue()
        first = self._invoke(["--plan", str(repo / SRC), "--class", "lint"], fq)
        assert first.exit_code == 0, first.output
        assert "5 enqueued" in first.output
        second = self._invoke(["--plan", str(repo / SRC), "--class", "lint"], fq)
        assert second.exit_code == 0
        assert "0 enqueued, 5 already present" in second.output

    def test_dirty_plan_exits_2(self, repo: Path) -> None:
        (repo / SRC).write_text(PLAN + "\n- [ ] new\n", encoding="utf-8")
        fq = FakeQueue()
        res = self._invoke(["--plan", str(repo / SRC), "--class", "docs"], fq)
        assert res.exit_code == 2
        assert "refused" in res.output and "uncommitted" in res.output
        assert fq.enqueued == []

    def test_bad_class_exits_2(self, repo: Path) -> None:
        res = self._invoke(["--plan", str(repo / SRC), "--class", "ops"], FakeQueue())
        assert res.exit_code == 2
        assert "--class must be one of" in res.output

    def test_dry_run_flag(self, repo: Path) -> None:
        fq = FakeQueue()
        res = self._invoke(["--plan", str(repo / SRC), "--class", "docs", "--dry-run"], fq)
        assert res.exit_code == 0, res.output
        assert "dry-run" in res.output and fq.enqueued == []
