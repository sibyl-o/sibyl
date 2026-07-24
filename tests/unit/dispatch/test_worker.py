"""Tests for the dispatch worker loop.

Mocks DispatchQueue + the resilient claude runner + the gate + git/gh
helpers; verifies the run_once orchestration drives the right state
transitions on each branch (no-changes, rate-limited→requeue,
iterate-to-green happy path, gate-red→needs-human, exception→retry).
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from sibyl.dispatch.claude_resilient import ClaudeResult
from sibyl.dispatch.queue import DispatchTask
from sibyl.dispatch.worker import MAX_RETRIES, WorkerResult, run_once


def _task(dispatch_id: int = 1, retry_count: int = 0, brief: str = "do thing") -> DispatchTask:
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


def _claude(status: str = "ok") -> ClaudeResult:
    return ClaudeResult(status=status, text="", returncode=0, waited_s=0.0, attempts=1, detail="")


@pytest.fixture
def mock_queue():
    q = MagicMock()
    with patch("sibyl.dispatch.worker.DispatchQueue", return_value=q):
        yield q


def _common_patches(tmp_path, *, claude_result, gate=(0, ""), changed=None):
    """Patch the worktree/claude/gate/git/gh seams for _execute."""
    changed = changed if changed is not None else ["docs/x.md"]
    return (
        patch("sibyl.dispatch.worker._require_binary"),
        patch("sibyl.dispatch.worker._make_worktree", return_value=tmp_path / "wt"),
        patch("sibyl.dispatch.worker._cleanup_worktree"),
        patch("sibyl.dispatch.worker.run_claude_resilient", return_value=claude_result),
        patch("sibyl.dispatch.worker._has_branch_changes", return_value=bool(changed)),
        patch("sibyl.dispatch.worker._run_gate", return_value=gate),
        patch("sibyl.dispatch.worker._has_dirty_tree", return_value=False),
        patch("sibyl.dispatch.worker._discard_lockfile_churn"),
        patch("sibyl.dispatch.worker._current_branch", return_value="claude/x"),
        patch("sibyl.dispatch.worker._git", return_value="abc123\n"),
        patch("sibyl.dispatch.worker._open_pr", return_value="https://example.com/pr/1"),
        patch("sibyl.dispatch.worker._changed_paths", return_value=changed),
        patch("sibyl.dispatch.worker._gh_runner", return_value=lambda args: (0, "", "")),
    )


class TestRunOnce:
    def test_empty_queue_returns_none(self, mock_queue) -> None:
        mock_queue.claim_next.return_value = None
        assert run_once() is None

    def test_dry_run_requeues_with_retry(self, mock_queue) -> None:
        mock_queue.claim_next.return_value = _task()
        result = run_once(dry_run=True)
        assert result.status == "dry_run"
        assert mock_queue.fail.call_args.kwargs.get("retry") is True

    def test_happy_path_green_completes(self, mock_queue, tmp_path) -> None:
        mock_queue.claim_next.return_value = _task()
        from contextlib import ExitStack

        with ExitStack() as es:
            for p in _common_patches(tmp_path, claude_result=_claude("ok"), gate=(0, "")):
                es.enter_context(p)
            result = run_once(repo_root=tmp_path)
        assert result.status == "completed"
        assert result.pr_url == "https://example.com/pr/1"
        mock_queue.complete.assert_called_once()
        outcome = mock_queue.complete.call_args.kwargs["outcome"]
        assert outcome["gate_green"] is True
        assert outcome["files_touched"] == 1

    def test_no_ping_when_automerged(self, mock_queue, tmp_path) -> None:
        """Complement mode: a safe+green PR that auto-merges stays silent."""
        from contextlib import ExitStack

        from sibyl.dispatch.automerge import MergeDecision

        mock_queue.claim_next.return_value = _task()
        with ExitStack() as es:
            for p in _common_patches(tmp_path, claude_result=_claude("ok"), gate=(0, "")):
                es.enter_context(p)
            es.enter_context(patch("sibyl.dispatch.worker.AUTOMERGE_ENABLED", True))
            es.enter_context(
                patch(
                    "sibyl.dispatch.worker.automerge.maybe_automerge",
                    return_value=MergeDecision("merged", "safe", "ok"),
                )
            )
            ping = es.enter_context(patch("sibyl.dispatch.worker._maybe_request_pr_approval"))
            run_once(repo_root=tmp_path)
        ping.assert_not_called()

    def test_ping_when_left_as_draft(self, mock_queue, tmp_path) -> None:
        """Green but non-safe diff → not merged → Telegram ping."""
        from contextlib import ExitStack

        from sibyl.dispatch.automerge import MergeDecision

        mock_queue.claim_next.return_value = _task()
        with ExitStack() as es:
            for p in _common_patches(tmp_path, claude_result=_claude("ok"), gate=(0, "")):
                es.enter_context(p)
            es.enter_context(patch("sibyl.dispatch.worker.AUTOMERGE_ENABLED", True))
            es.enter_context(
                patch(
                    "sibyl.dispatch.worker.automerge.maybe_automerge",
                    return_value=MergeDecision("left_as_draft", "needs_human", "non-safe"),
                )
            )
            ping = es.enter_context(patch("sibyl.dispatch.worker._maybe_request_pr_approval"))
            run_once(repo_root=tmp_path)
        ping.assert_called_once()
        assert ping.call_args.kwargs["reason"] == "left_as_draft"

    def test_ping_when_gate_red_needs_human(self, mock_queue, tmp_path) -> None:
        """Red gate → [needs-human] draft → Telegram ping."""
        from contextlib import ExitStack

        mock_queue.claim_next.return_value = _task()
        with ExitStack() as es:
            for p in _common_patches(tmp_path, claude_result=_claude("ok"), gate=(1, "boom")):
                es.enter_context(p)
            ping = es.enter_context(patch("sibyl.dispatch.worker._maybe_request_pr_approval"))
            run_once(repo_root=tmp_path)
        ping.assert_called_once()
        assert ping.call_args.kwargs["reason"] == "skipped_red"

    def test_automerge_off_leaves_for_human_no_gh(self, mock_queue, tmp_path) -> None:
        """Default (automerge off): green PR is left for a human and
        maybe_automerge is NOT called (so no `gh pr checks --watch` hang)."""
        mock_queue.claim_next.return_value = _task()
        from contextlib import ExitStack

        with ExitStack() as es:
            for p in _common_patches(tmp_path, claude_result=_claude("ok"), gate=(0, "")):
                es.enter_context(p)
            mm = es.enter_context(patch("sibyl.dispatch.worker.automerge.maybe_automerge"))
            es.enter_context(patch("sibyl.dispatch.worker.AUTOMERGE_ENABLED", False))
            result = run_once(repo_root=tmp_path)
        assert result.status == "completed"
        mm.assert_not_called()
        assert mock_queue.complete.call_args.kwargs["outcome"]["merge_action"] == "left_for_human"

    def test_automerge_on_invokes_maybe_automerge(self, mock_queue, tmp_path) -> None:
        mock_queue.claim_next.return_value = _task()
        from contextlib import ExitStack

        from sibyl.dispatch.automerge import MergeDecision

        with ExitStack() as es:
            for p in _common_patches(tmp_path, claude_result=_claude("ok"), gate=(0, "")):
                es.enter_context(p)
            es.enter_context(patch("sibyl.dispatch.worker.AUTOMERGE_ENABLED", True))
            mm = es.enter_context(
                patch(
                    "sibyl.dispatch.worker.automerge.maybe_automerge",
                    return_value=MergeDecision("merged", "safe", "ok"),
                )
            )
            result = run_once(repo_root=tmp_path)
        assert result.status == "completed"
        mm.assert_called_once()
        assert mock_queue.complete.call_args.kwargs["outcome"]["merge_action"] == "merged"

    def test_no_changes_fails_without_retry(self, mock_queue, tmp_path) -> None:
        mock_queue.claim_next.return_value = _task()
        from contextlib import ExitStack

        with ExitStack() as es:
            for p in _common_patches(tmp_path, claude_result=_claude("ok"), changed=[]):
                es.enter_context(p)
            result = run_once(repo_root=tmp_path)
        assert result.status == "no_changes"
        assert mock_queue.fail.call_args.kwargs.get("retry") is False

    def test_rate_limited_requeues(self, mock_queue, tmp_path) -> None:
        mock_queue.claim_next.return_value = _task()
        from contextlib import ExitStack

        with ExitStack() as es:
            for p in _common_patches(tmp_path, claude_result=_claude("rate_limited_gaveup")):
                es.enter_context(p)
            result = run_once(repo_root=tmp_path)
        assert result.status == "retried"
        assert result.error == "rate_limited"
        assert mock_queue.fail.call_args.kwargs.get("retry") is True

    def test_gate_red_after_iters_opens_draft_needs_human(self, mock_queue, tmp_path) -> None:
        mock_queue.claim_next.return_value = _task()
        from contextlib import ExitStack

        # Gate always red; claude always ok → exhausts MAX_GATE_ITERS.
        with ExitStack() as es:
            for p in _common_patches(tmp_path, claude_result=_claude("ok"), gate=(1, "boom")):
                es.enter_context(p)
            result = run_once(repo_root=tmp_path)
        assert result.status == "needs_human"
        assert result.pr_url == "https://example.com/pr/1"
        # Handed off, not retried.
        assert mock_queue.fail.call_args.kwargs.get("retry") is False
        mock_queue.complete.assert_not_called()

    def test_missing_claude_binary_retries(self, mock_queue, tmp_path) -> None:
        mock_queue.claim_next.return_value = _task(retry_count=0)

        def _missing(name: str, label: str) -> None:
            if name == "claude":
                raise RuntimeError(f"{label} not on PATH")

        with patch("sibyl.dispatch.worker._require_binary", side_effect=_missing):
            result = run_once(repo_root=tmp_path)
        assert result.status in ("retried", "failed")
        err = mock_queue.fail.call_args.args[1]
        assert "claude" in err.lower()

    def test_exception_at_max_retries_marks_failed(self, mock_queue, tmp_path) -> None:
        mock_queue.claim_next.return_value = _task(retry_count=MAX_RETRIES)
        with (
            patch("sibyl.dispatch.worker._require_binary"),
            patch("sibyl.dispatch.worker._make_worktree", side_effect=RuntimeError("boom")),
        ):
            result = run_once(repo_root=tmp_path)
        assert result.status == "failed"
        assert mock_queue.fail.call_args.kwargs.get("retry") is False


class TestChangedPaths:
    def test_uses_merge_base_three_dot(self) -> None:
        """_changed_paths must diff against the merge-base (three-dot), not
        the moving origin/main tip (two-dot) — else files merged by other
        sessions mid-run inflate the count and falsely trip needs_human."""
        from sibyl.dispatch import worker

        calls: list[tuple] = []

        def fake_git(cwd, *args):
            calls.append(args)
            return "docs/x.md\n"

        with patch("sibyl.dispatch.worker._git", side_effect=fake_git):
            paths = worker._changed_paths("/wt", "claude/dispatch-9-2026-06-02")
        assert paths == ["docs/x.md"]
        assert calls == [("diff", "--name-only", "origin/main...claude/dispatch-9-2026-06-02")]


class TestWorkerResult:
    def test_dataclass_fields(self) -> None:
        r = WorkerResult(dispatch_id=7, status="completed", pr_url="https://x", error=None)
        assert r.dispatch_id == 7
        assert r.status == "completed"
        assert r.pr_url == "https://x"


def test_maybe_request_pr_approval_enqueues_and_notifies(monkeypatch) -> None:
    """The Option-C path: enqueue a PR chat-action (audit) AND send a
    one-way Telegram notice carrying the copy-pasteable resolve commands."""
    from sibyl.chat_ops.telegram_sender import SendResult
    from sibyl.dispatch import worker

    captured: dict = {}

    class _FakeCA:
        def request(self, kind, payload, **kw):
            captured["kind"] = kind
            captured["payload"] = payload
            captured["requested_by"] = kw.get("requested_by")
            return 42

    def _fake_send(text, **kw):
        captured["text"] = text
        captured["parse_mode"] = kw.get("parse_mode")
        return SendResult(ok=True, message_id=1)

    monkeypatch.setattr("sibyl.chat_ops.actions.ChatActions", lambda: _FakeCA())
    monkeypatch.setattr("sibyl.chat_ops.telegram_sender.send_telegram_text", _fake_send)

    worker._maybe_request_pr_approval(
        _task(dispatch_id=7, brief="do X"),
        "https://github.com/sibyl-o/sibyl/pull/658",
        reason="skipped_red",
        green=False,
    )
    assert captured["kind"] == "PR"
    assert captured["payload"]["pr_url"].endswith("/pull/658")
    assert "pull/658" in captured["text"]
    assert "sibyl chatops resolve 42 --confirm" in captured["text"]
    assert "sibyl chatops resolve 42 --deny" in captured["text"]
    assert captured["parse_mode"] is None  # keep command copy-pasteable


def test_maybe_request_pr_approval_failsoft_on_enqueue_error(monkeypatch) -> None:
    """A chat_ops/DB hiccup must never raise out of the worker."""
    from sibyl.dispatch import worker

    class _BoomCA:
        def request(self, *a, **k):
            raise RuntimeError("db down")

    monkeypatch.setattr("sibyl.chat_ops.actions.ChatActions", lambda: _BoomCA())
    # must not raise
    worker._maybe_request_pr_approval(
        _task(), "https://github.com/sibyl-o/sibyl/pull/1", reason="x", green=True
    )


def test_maybe_request_pr_approval_suppressed_when_disabled(monkeypatch) -> None:
    """Freeze mode: SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL=0 → the PR opens but
    NO chat-action / Telegram nudge is emitted, so nothing prompts a one-tap
    merge. The PR queues on GitHub for manual review."""
    from sibyl.dispatch import worker

    monkeypatch.setenv("SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL", "0")
    called = {"ca": False, "send": False}

    class _SpyCA:
        def request(self, *a, **k):
            called["ca"] = True
            return 1

    def _spy_send(*a, **k):
        called["send"] = True

    monkeypatch.setattr("sibyl.chat_ops.actions.ChatActions", lambda: _SpyCA())
    monkeypatch.setattr("sibyl.chat_ops.telegram_sender.send_telegram_text", _spy_send)

    worker._maybe_request_pr_approval(
        _task(dispatch_id=99),
        "https://github.com/sibyl-o/sibyl/pull/9",
        reason="left_for_human",
        green=True,
    )
    assert called["ca"] is False, "must not enqueue a PR chat-action when suppressed"
    assert called["send"] is False, "must not send a Telegram merge nudge when suppressed"


def test_merge_approval_requests_enabled_default_on(monkeypatch) -> None:
    """Default (unset) keeps the tap-to-approve flow; only '0' disables it."""
    from sibyl.dispatch import worker

    monkeypatch.delenv("SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL", raising=False)
    assert worker._merge_approval_requests_enabled() is True
    monkeypatch.setenv("SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL", "0")
    assert worker._merge_approval_requests_enabled() is False


def test_worktree_cleanup_runs_even_on_no_changes(mock_queue, tmp_path) -> None:
    """The worktree must be removed on every outcome (here: no-changes)."""
    from contextlib import ExitStack

    mock_queue.claim_next.return_value = _task()
    with ExitStack() as es:
        es.enter_context(patch("sibyl.dispatch.worker._require_binary"))
        es.enter_context(
            patch("sibyl.dispatch.worker._make_worktree", return_value=tmp_path / "wt")
        )
        es.enter_context(
            patch("sibyl.dispatch.worker.run_claude_resilient", return_value=_claude("ok"))
        )
        es.enter_context(patch("sibyl.dispatch.worker._has_branch_changes", return_value=False))
        cleanup = es.enter_context(patch("sibyl.dispatch.worker._cleanup_worktree"))
        result = run_once(repo_root=tmp_path)
    assert result.status == "no_changes"
    cleanup.assert_called_once()


class TestOpenPrAdoptsExisting:
    """The briefed claude session opens its own PR, so _open_pr must adopt an
    existing one instead of failing the task (tasks 23/27/29 — audit bonus)."""

    def test_adopts_pre_existing_pr_without_creating(self, tmp_path):
        import subprocess

        from sibyl.dispatch import worker

        created = {"n": 0}

        def fake_run(cmd, **kwargs):
            if "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="https://gh/pr/777\n", stderr="")
            created["n"] += 1  # gh pr create — must NOT be reached
            return subprocess.CompletedProcess(cmd, 0, stdout="https://gh/pr/NEW\n", stderr="")

        with patch.object(worker.subprocess, "run", side_effect=fake_run):
            url = worker._open_pr(tmp_path, task=_task(), branch="claude/x", green=True)
        assert url == "https://gh/pr/777"
        assert created["n"] == 0  # adopted, did not create a duplicate

    def test_adopts_on_create_already_exists_race(self, tmp_path):
        import subprocess

        from sibyl.dispatch import worker

        calls = {"list": 0}

        def fake_run(cmd, **kwargs):
            if "list" in cmd:
                calls["list"] += 1
                # First check: none; after create races, second check finds it.
                out = "" if calls["list"] == 1 else "https://gh/pr/888\n"
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
            # gh pr create fails because a PR already exists.
            raise subprocess.CalledProcessError(1, cmd, stderr="a pull request already exists")

        with patch.object(worker.subprocess, "run", side_effect=fake_run):
            url = worker._open_pr(tmp_path, task=_task(), branch="claude/x", green=True)
        assert url == "https://gh/pr/888"

    def test_raises_when_create_fails_and_no_pr(self, tmp_path):
        import subprocess

        from sibyl.dispatch import worker

        def fake_run(cmd, **kwargs):
            if "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise subprocess.CalledProcessError(1, cmd, stderr="boom")

        with (
            patch.object(worker.subprocess, "run", side_effect=fake_run),
            pytest.raises(RuntimeError, match="no existing PR"),
        ):
            worker._open_pr(tmp_path, task=_task(), branch="claude/x", green=True)

    def test_existing_pr_url_empty_is_none(self, tmp_path):
        import subprocess

        from sibyl.dispatch import worker

        with patch.object(
            worker.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, stdout="\n", stderr=""),
        ):
            assert worker._existing_pr_url(tmp_path, "claude/x") is None
