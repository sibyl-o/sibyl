"""Tests for the dispatch worker loop.

Mocks DispatchQueue + subprocess helpers; verifies the run_once
orchestration drives the right state transitions on each branch
(no-changes, no-PR, happy-path, exception → retry-or-fail).
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from sibyl.dispatch.queue import DispatchTask
from sibyl.dispatch.worker import MAX_RETRIES, WorkerResult, run_once


def _task(
    dispatch_id: int = 1, retry_count: int = 0, brief: str = "do thing"
) -> DispatchTask:
    return DispatchTask(
        dispatch_id=dispatch_id,
        parent_session="parent:1",
        worker_session="worker:1",
        subtask_brief=brief,
        payload={},
        status="claimed",
        priority=5,
        retry_count=retry_count,
        created_at=datetime.now(UTC),
    )


@pytest.fixture
def mock_queue():
    q = MagicMock()
    with patch("sibyl.dispatch.worker.DispatchQueue", return_value=q):
        yield q


class TestRunOnce:
    def test_empty_queue_returns_none(self, mock_queue) -> None:
        mock_queue.claim_next.return_value = None
        assert run_once() is None

    def test_dry_run_requeues_with_retry(self, mock_queue) -> None:
        mock_queue.claim_next.return_value = _task()
        result = run_once(dry_run=True)
        assert isinstance(result, WorkerResult)
        assert result.status == "dry_run"
        mock_queue.fail.assert_called_once()
        kwargs = mock_queue.fail.call_args.kwargs
        assert kwargs.get("retry") is True

    def test_happy_path_calls_complete(self, mock_queue, tmp_path) -> None:
        mock_queue.claim_next.return_value = _task()
        with (
            patch("sibyl.dispatch.worker._require_binary"),
            patch(
                "sibyl.dispatch.worker._make_worktree",
                return_value=tmp_path / "wt",
            ),
            patch("sibyl.dispatch.worker._run_claude", return_value=0),
            patch("sibyl.dispatch.worker._has_branch_changes", return_value=True),
            patch("sibyl.dispatch.worker._has_dirty_tree", return_value=False),
            patch("sibyl.dispatch.worker._current_branch", return_value="claude/x"),
            patch("sibyl.dispatch.worker._git", return_value="abc123\n"),
            patch(
                "sibyl.dispatch.worker._open_pr",
                return_value="https://example.com/pr/1",
            ),
            patch("sibyl.dispatch.worker._count_changed_files", return_value=3),
        ):
            result = run_once(repo_root=tmp_path)
        assert result is not None
        assert result.status == "completed"
        assert result.pr_url == "https://example.com/pr/1"
        mock_queue.complete.assert_called_once()
        kwargs = mock_queue.complete.call_args.kwargs
        assert kwargs["pr_url"] == "https://example.com/pr/1"
        assert kwargs["outcome"]["files_touched"] == 3
        assert kwargs["outcome"]["commit"] == "abc123"

    def test_no_changes_fails_without_retry(self, mock_queue, tmp_path) -> None:
        mock_queue.claim_next.return_value = _task()
        with (
            patch("sibyl.dispatch.worker._require_binary"),
            patch(
                "sibyl.dispatch.worker._make_worktree", return_value=tmp_path / "wt"
            ),
            patch("sibyl.dispatch.worker._run_claude", return_value=0),
            patch("sibyl.dispatch.worker._has_branch_changes", return_value=False),
        ):
            result = run_once(repo_root=tmp_path)
        assert result is not None
        assert result.status == "no_changes"
        mock_queue.fail.assert_called_once()
        kwargs = mock_queue.fail.call_args.kwargs
        assert kwargs.get("retry") is False

    def test_claude_nonzero_exit_triggers_retry(self, mock_queue, tmp_path) -> None:
        # retry_count=0 → still room to retry (MAX_RETRIES=2)
        mock_queue.claim_next.return_value = _task(retry_count=0)
        with (
            patch("sibyl.dispatch.worker._require_binary"),
            patch(
                "sibyl.dispatch.worker._make_worktree", return_value=tmp_path / "wt"
            ),
            patch("sibyl.dispatch.worker._run_claude", return_value=1),
        ):
            result = run_once(repo_root=tmp_path)
        assert result is not None
        assert result.status == "retried"
        mock_queue.fail.assert_called_once()
        assert mock_queue.fail.call_args.kwargs.get("retry") is True

    def test_claude_nonzero_at_max_retries_marks_failed(
        self, mock_queue, tmp_path
    ) -> None:
        mock_queue.claim_next.return_value = _task(retry_count=MAX_RETRIES)
        with (
            patch("sibyl.dispatch.worker._require_binary"),
            patch(
                "sibyl.dispatch.worker._make_worktree", return_value=tmp_path / "wt"
            ),
            patch("sibyl.dispatch.worker._run_claude", return_value=1),
        ):
            result = run_once(repo_root=tmp_path)
        assert result is not None
        assert result.status == "failed"
        assert mock_queue.fail.call_args.kwargs.get("retry") is False


class TestWorkerResult:
    def test_dataclass_fields(self) -> None:
        r = WorkerResult(
            dispatch_id=7, status="completed", pr_url="https://x", error=None
        )
        assert r.dispatch_id == 7
        assert r.status == "completed"
        assert r.pr_url == "https://x"
        assert r.error is None


class TestBinaryRequirement:
    def test_missing_claude_raises(self, mock_queue, tmp_path) -> None:
        mock_queue.claim_next.return_value = _task()

        def _missing(name: str, label: str) -> None:
            if name == "claude":
                raise RuntimeError(f"{label} not on PATH")

        with patch("sibyl.dispatch.worker._require_binary", side_effect=_missing):
            result = run_once(repo_root=tmp_path)
        assert result is not None
        # Wrapped exception → retried (retry_count=0 < MAX_RETRIES)
        assert result.status in ("retried", "failed")
        mock_queue.fail.assert_called_once()
        err = mock_queue.fail.call_args.args[1]
        assert "claude" in err.lower()
