"""``sibyl dispatch seed`` — merged plan file → pilot-classed queue rows.

Parse is pure and tested on an inline plan; seeding is tested against an
in-memory fake queue (content-hash idempotency, the ``plan_superseded``
cancel, in-flight rows, legacy positional rows, dry-run); the
merged-artifact contract is tested against a REAL throwaway git repository
with a real ``origin/main`` ref (dirty / staged / untracked / unmerged /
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
    AUTHORIZED_REF,
    PILOT_CLASS_CHOICES,
    SUPERSEDED_REASON,
    NotCommittedError,
    PlanTask,
    build_brief,
    is_plan_path,
    normalize_task_text,
    parse_plan,
    require_committed,
    require_merged,
    seed_plan,
    seed_plan_file,
    task_hash,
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
            error_message=None,
        )
        self.rows.append(row)
        self.enqueued.append({"id": self._next, "payload": row.payload, "brief": subtask_brief})
        return self._next

    def cancel(self, dispatch_id, *, reason=None):
        # Models `DispatchQueue.cancel`: the reason lands in `error_message`.
        # That field is the ONLY thing distinguishing a plan-supersession
        # tombstone from an operator's bare cancel (S1), so a fake that
        # dropped it could not tell the two apart — and could not catch the
        # bug.
        self.cancelled.append((dispatch_id, reason))
        for r in self.rows:
            if r.dispatch_id == dispatch_id:
                r.status = "cancelled"
                r.error_message = reason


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
            "task_hash": task_hash("**Task 1: write the failing test**"),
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

    def test_completed_rows_are_not_reseeded(self) -> None:
        fq = FakeQueue()
        parsed = parse_plan(PLAN)
        seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        fq.rows[0].status = "completed"
        res = seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        assert res.enqueued == [] and 0 in res.skipped_existing

    def test_a_new_sha_alone_supersedes_nothing(self) -> None:
        """Panel R10: identity is CONTENT. Any commit touching the plan used
        to invalidate every row of the previous sha, so a whitespace fix
        cancelled and re-seeded the entire plan."""
        fq = FakeQueue()
        parsed = parse_plan(PLAN)
        seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        res = seed_plan(source=SRC, source_sha="bbb", parsed=parsed, task_class="docs", queue=fq)
        assert res.enqueued == [] and res.superseded == [] and fq.cancelled == []
        assert res.skipped_existing == [0, 1, 2, 3, 4]

    def test_only_the_edited_line_is_superseded_and_reseeded(self) -> None:
        fq = FakeQueue()
        seed_plan(
            source=SRC, source_sha="aaa", parsed=parse_plan(PLAN), task_class="docs", queue=fq
        )
        ids = [r.dispatch_id for r in fq.rows]
        edited = parse_plan(PLAN.replace("star bullets count too", "STAR bullets count too"))
        res = seed_plan(source=SRC, source_sha="bbb", parsed=edited, task_class="docs", queue=fq)
        assert res.superseded == [ids[2]]
        assert len(res.enqueued) == 1
        assert sorted(res.skipped_existing) == [0, 1, 3, 4]
        assert all(reason == SUPERSEDED_REASON for _, reason in fq.cancelled)

    def test_a_superseded_then_restored_line_reseeds(self) -> None:
        """Panel round 2, S1: a `plan_superseded` tombstone is a decision
        about the PLAN, and the plan just reversed it.

        Sequence: seed the plan → drop one task line and re-seed (its queued
        row is cancelled `plan_superseded`) → put the line back VERBATIM and
        re-seed. Before the fix the tombstone still occupied the line's
        content key, so the third seed enqueued nothing and reported the line
        as `skipped_existing` — a reviewed plan asking for a task the queue
        would never run again, with no error anywhere.
        """
        fq = FakeQueue()
        dropped_line = "* [ ] star bullets count too"
        assert dropped_line in PLAN
        without = PLAN.replace(dropped_line + "\n", "")

        first = seed_plan(
            source=SRC, source_sha="aaa", parsed=parse_plan(PLAN), task_class="docs", queue=fq
        )
        assert len(first.enqueued) == 5
        dropped_id = first.enqueued[2]

        second = seed_plan(
            source=SRC, source_sha="bbb", parsed=parse_plan(without), task_class="docs", queue=fq
        )
        assert second.superseded == [dropped_id]
        assert fq.cancelled == [(dropped_id, SUPERSEDED_REASON)]

        # The operator puts the line back, byte for byte.
        third = seed_plan(
            source=SRC, source_sha="ccc", parsed=parse_plan(PLAN), task_class="docs", queue=fq
        )
        assert len(third.enqueued) == 1, "the restored line must be queued again"
        restored = fq.enqueued[-1]["payload"]
        assert restored["task_hash"] == task_hash("star bullets count too")
        assert restored["source_sha"] == "ccc"
        # …and the tombstone itself is untouched: it is not "in the plan"
        # again, a NEW row is.
        tomb = next(r for r in fq.rows if r.dispatch_id == dropped_id)
        assert tomb.status == "cancelled" and tomb.error_message == SUPERSEDED_REASON

    def test_a_bare_cancel_is_still_remembered(self) -> None:
        """The exception is narrow: only THIS command's `plan_superseded`
        tombstone yields the key. An operator who cancelled a row on purpose
        (no reason, or a different one) has made a decision about the WORK,
        and re-seeding must not undo it."""
        for reason in (None, "operator: not now"):
            fq = FakeQueue()
            seed_plan(
                source=SRC, source_sha="aaa", parsed=parse_plan(PLAN), task_class="docs", queue=fq
            )
            fq.rows[2].status = "cancelled"
            fq.rows[2].error_message = reason
            res = seed_plan(
                source=SRC, source_sha="bbb", parsed=parse_plan(PLAN), task_class="docs", queue=fq
            )
            assert res.enqueued == [], f"reason={reason!r} should stay remembered"
            assert sorted(res.skipped_existing) == [0, 1, 2, 3, 4]

    def test_terminal_rows_of_a_dropped_line_are_left_alone(self) -> None:
        fq = FakeQueue()
        seed_plan(
            source=SRC, source_sha="aaa", parsed=parse_plan(PLAN), task_class="docs", queue=fq
        )
        fq.rows[2].status = "completed"
        edited = parse_plan(PLAN.replace("star bullets count too", "STAR bullets count too"))
        res = seed_plan(source=SRC, source_sha="bbb", parsed=edited, task_class="docs", queue=fq)
        assert res.superseded == [] and fq.cancelled == []
        assert fq.rows[2].status == "completed"

    def test_ticking_one_box_reseeds_nothing_for_the_untouched_lines(self) -> None:
        """The R10 scenario, end to end: the operator completes task 1 and
        ticks its box. Every line below shifts up one index. Under the old
        positional key that renumbering re-ran completed work and silently
        retried failed lines; under a content key nothing moves."""
        fq = FakeQueue()
        first = seed_plan(
            source=SRC, source_sha="aaa", parsed=parse_plan(PLAN), task_class="docs", queue=fq
        )
        assert len(first.enqueued) == 5
        by_id = {r.dispatch_id: r for r in fq.rows}
        by_id[first.enqueued[0]].status = "completed"  # task 0 shipped
        by_id[first.enqueued[1]].status = "failed"  # task 1 died
        ticked = PLAN.replace(
            "- [ ] **Task 1: write the failing test**", "- [x] **Task 1: write the failing test**"
        )
        parsed = parse_plan(ticked)
        assert len(parsed.tasks) == 4  # the ticked line is no longer a task
        assert [t.index for t in parsed.tasks] == [0, 1, 2, 3]  # EVERYTHING renumbered

        res = seed_plan(source=SRC, source_sha="bbb", parsed=parsed, task_class="docs", queue=fq)
        assert res.enqueued == []  # zero new rows for the untouched lines
        assert sorted(res.skipped_existing) == [0, 1, 2, 3]
        assert len(fq.rows) == 5
        # The ticked line's own row is now unreferenced by the plan, but it is
        # COMPLETED — terminal rows are never touched.
        assert fq.cancelled == [] and res.superseded == []
        assert by_id[first.enqueued[1]].status == "failed"  # not retried

    @pytest.mark.parametrize("status", ["claimed", "in_progress"])
    def test_in_flight_row_survives_supersession_and_is_listed(self, status) -> None:
        """Panel R1: a worker has no cancellation channel. Cancelling the row
        it is running only guarantees its `complete()` raises and orphans the
        PR — so the row is LEFT ALONE and reported instead."""
        fq = FakeQueue()
        seed_plan(
            source=SRC, source_sha="aaa", parsed=parse_plan(PLAN), task_class="docs", queue=fq
        )
        ids = [r.dispatch_id for r in fq.rows]
        fq.rows[2].status = status
        edited = parse_plan(PLAN.replace("star bullets count too", "STAR bullets count too"))
        res = seed_plan(source=SRC, source_sha="bbb", parsed=edited, task_class="docs", queue=fq)
        assert res.in_flight == [ids[2]]
        assert res.superseded == []
        assert ids[2] not in [cid for cid, _ in fq.cancelled]
        assert fq.rows[2].status == status  # untouched
        assert res.as_dict()["in_flight"] == [ids[2]]

    def test_legacy_rows_without_a_task_hash_still_key_positionally(self) -> None:
        """Rows seeded before content hashing keep working: same sha = the
        line is present, different sha = superseded, as they were written."""
        legacy = [
            SimpleNamespace(
                dispatch_id=10 + i,
                payload={"source": SRC, "source_sha": "aaa", "task_index": i},
                status="queued",
            )
            for i in range(5)
        ]
        fq = FakeQueue(legacy)
        parsed = parse_plan(PLAN)
        same = seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        assert same.enqueued == [] and sorted(same.skipped_existing) == [0, 1, 2, 3, 4]

        fq2 = FakeQueue(
            [
                SimpleNamespace(
                    dispatch_id=10 + i,
                    payload={"source": SRC, "source_sha": "aaa", "task_index": i},
                    status="queued",
                )
                for i in range(5)
            ]
        )
        other = seed_plan(source=SRC, source_sha="bbb", parsed=parsed, task_class="docs", queue=fq2)
        assert sorted(other.superseded) == [10, 11, 12, 13, 14]
        assert len(other.enqueued) == 5

    def test_dry_run_writes_nothing(self) -> None:
        fq = FakeQueue()
        seed_plan(
            source=SRC, source_sha="aaa", parsed=parse_plan(PLAN), task_class="docs", queue=fq
        )
        edited = parse_plan(PLAN.replace("star bullets count too", "STAR bullets count too"))
        res = seed_plan(
            source=SRC, source_sha="bbb", parsed=edited, task_class="docs", queue=fq, dry_run=True
        )
        assert res.dry_run and res.enqueued == [-1]
        assert len(res.superseded) == 1 and fq.cancelled == []  # reported, not done
        assert len(fq.rows) == 5


class TestTaskHash:
    def test_whitespace_only_differences_are_the_same_task(self) -> None:
        assert task_hash("  run   the tests  ") == task_hash("run the tests")
        assert normalize_task_text(" a \t b\n") == "a b"

    def test_any_real_edit_is_a_new_task(self) -> None:
        assert task_hash("run the tests") != task_hash("run the test")
        assert task_hash("run the tests") != task_hash("Run the tests")

    def test_a_repeated_line_seeds_one_row(self) -> None:
        """Two identical task lines are indistinguishable under a content
        key; seeding two rows would guarantee a duplicate PR."""
        fq = FakeQueue()
        parsed = parse_plan("# p\n\n- [ ] do the thing\n- [ ] do the thing\n")
        res = seed_plan(source=SRC, source_sha="aaa", parsed=parsed, task_class="docs", queue=fq)
        assert res.n_tasks == 2 and len(res.enqueued) == 1
        assert res.skipped_existing == [1]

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


def _publish(root: Path) -> None:
    """Point `origin/main` at HEAD — i.e. "the operator merged it"."""
    _git(root, "update-ref", f"refs/remotes/{AUTHORIZED_REF}", "HEAD")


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
    _publish(root)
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


class TestRequireMerged:
    """Panel R12 — a committed artifact is not an AUTHORIZED one."""

    def test_merged_blob_passes(self, repo: Path) -> None:
        require_merged(repo, SRC, require_committed(repo, SRC))

    def test_committed_but_unmerged_is_refused(self, repo: Path) -> None:
        """The attack the rule closes: an agent writes a plan in its own
        worktree, commits it, and seeds itself work no human ever saw."""
        (repo / SRC).write_text(PLAN + "\n- [ ] ship my own idea\n", encoding="utf-8")
        _git(repo, "commit", "-q", "-am", "agent edits the plan")
        with pytest.raises(NotCommittedError, match="not the blob"):
            require_merged(repo, SRC, require_committed(repo, SRC))

    def test_a_file_absent_from_origin_main_is_refused(self, repo: Path) -> None:
        new = "docs/superpowers/plans/mine.md"
        (repo / new).write_text("- [ ] ship my own idea\n", encoding="utf-8")
        _git(repo, "add", new)
        _git(repo, "commit", "-q", "-m", "new plan, never merged")
        with pytest.raises(NotCommittedError, match=f"not on {AUTHORIZED_REF}"):
            require_merged(repo, new, require_committed(repo, new))

    def test_a_missing_origin_main_is_a_refusal_not_a_pass(self, tmp_path: Path) -> None:
        """An unfetched or misconfigured remote must never read as
        authorization."""
        root = tmp_path / "lonely"
        (root / "docs/superpowers/plans").mkdir(parents=True)
        subprocess.run(["git", "-C", str(root), "init", "-q", "-b", "main"], check=True)
        _git(root, "config", "user.email", "t@example.com")
        _git(root, "config", "user.name", "t")
        _git(root, "config", "commit.gpgsign", "false")
        (root / SRC).write_text(PLAN, encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "plan")
        with pytest.raises(NotCommittedError, match=f"not on {AUTHORIZED_REF}"):
            require_merged(root, SRC, require_committed(root, SRC))


class TestSeedPlanFile:
    def test_end_to_end_records_blob_sha(self, repo: Path) -> None:
        fq = FakeQueue()
        res = seed_plan_file(repo / SRC, task_class="tests", queue=fq)
        assert res.source == SRC
        assert res.source_sha == _git(repo, "rev-parse", f"HEAD:{SRC}")
        assert len(res.enqueued) == 5
        assert all(r.payload["class"] == "tests" for r in fq.rows)

    def test_edit_merge_then_reseed_supersedes_only_the_edited_line(self, repo: Path) -> None:
        fq = FakeQueue()
        first = seed_plan_file(repo / SRC, task_class="docs", queue=fq)
        (repo / SRC).write_text(PLAN.replace("star bullets", "STAR bullets"), encoding="utf-8")
        _git(repo, "commit", "-q", "-am", "edit plan")
        _publish(repo)  # the operator merges the edit
        second = seed_plan_file(repo / SRC, task_class="docs", queue=fq)
        assert second.source_sha != first.source_sha
        assert second.superseded == [first.enqueued[2]]
        assert len(second.enqueued) == 1

    def test_unmerged_plan_refused(self, repo: Path) -> None:
        fq = FakeQueue()
        (repo / SRC).write_text(PLAN + "\n- [ ] ship my own idea\n", encoding="utf-8")
        _git(repo, "commit", "-q", "-am", "agent edits the plan")  # committed, NOT merged
        with pytest.raises(NotCommittedError, match="not the blob"):
            seed_plan_file(repo / SRC, task_class="docs", queue=fq)
        assert fq.enqueued == []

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

    def test_unmerged_plan_exits_2(self, repo: Path) -> None:
        (repo / SRC).write_text(PLAN + "\n- [ ] ship my own idea\n", encoding="utf-8")
        _git(repo, "commit", "-q", "-am", "agent edits the plan")
        fq = FakeQueue()
        res = self._invoke(["--plan", str(repo / SRC), "--class", "docs"], fq)
        assert res.exit_code == 2
        assert "refused" in res.output and fq.enqueued == []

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
