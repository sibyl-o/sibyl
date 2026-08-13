"""Unit tests for the extracted generic PR writer.

Mirrors the kill_switch_investigator test's real-git / fake-gh pattern: local
git ops run for real against a throwaway repo so we exercise genuine
worktree/apply/commit/cleanup mechanics; ``git push`` and ``gh`` are stubbed
(the repo has no remote, and we don't want to hit GitHub).

The worktree-isolation tests guard the gmk stranding class: the source
checkout (on gmk, the prod /home/sibyl/sibyl checkout whose pre-commit guard
forbids main-checkout commits) must never be branched, dirtied, or committed
in — all mutation happens in a throwaway worktree that is removed on every
path.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sibyl.optim.pr_writer import (
    PRResult,
    draft_pr_from_diff,
    extract_pr_url,
    scrubbed_env,
)


@pytest.fixture
def tmp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@sibyl"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    (repo / "TARGET.md").write_text("alpha\nbeta\ngamma\n")
    subprocess.run(["git", "add", "TARGET.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def _clean_diff(repo: Path) -> str:
    """Produce a real unified diff that applies cleanly against TARGET.md."""
    target = repo / "TARGET.md"
    original = target.read_text()
    target.write_text("alpha\nBETA\ngamma\n")
    diff = subprocess.run(
        ["git", "diff", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    target.write_text(original)
    assert "diff --git" in diff
    return diff


def _make_runner(repo: Path, *, gh_result: subprocess.CompletedProcess | Exception | None = None):
    """Real git (push stubbed) + controllable gh.

    ``gh_result``:
      * ``None``  → gh returns a stub PR URL (success),
      * a ``CompletedProcess`` → returned (and raises CalledProcessError if
        ``check`` and rc!=0, mirroring real subprocess.run),
      * an ``Exception`` instance → raised (e.g. FileNotFoundError / Timeout).
    """

    calls: list[list[str]] = []

    def _run(cmd, **kwargs):
        argv = list(cmd)
        calls.append(argv)
        key0 = argv[0] if argv else ""
        if key0 == "git" and len(argv) >= 2 and argv[1] == "push":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if key0 == "git":
            return subprocess.run(cmd, **kwargs)
        if key0 == "gh":
            if isinstance(gh_result, Exception):
                raise gh_result
            res = gh_result or subprocess.CompletedProcess(
                cmd, 0, stdout="https://example/pr/7\n", stderr=""
            )
            if kwargs.get("check") and res.returncode != 0:
                raise subprocess.CalledProcessError(res.returncode, cmd, res.stdout, res.stderr)
            return res
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return _run, calls


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def _branch_exists(repo: Path, branch: str) -> bool:
    out = subprocess.run(
        ["git", "branch", "--list", branch], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    return bool(out.strip())


def _current_branch(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _status_porcelain(repo: Path) -> str:
    return subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout


def _worktree_count(repo: Path) -> int:
    out = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sum(1 for ln in out.splitlines() if ln.startswith("worktree "))


def _show(repo: Path, ref: str, path: str) -> str:
    return subprocess.run(
        ["git", "show", f"{ref}:{path}"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout


# ── helpers ────────────────────────────────────────────────────────────


def test_scrubbed_env_strips_api_keys(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    monkeypatch.setenv("CLAUDE_CODE_API_KEY", "ck")
    monkeypatch.setenv("PATH", "/usr/bin")
    env = scrubbed_env()
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert "CLAUDE_CODE_API_KEY" not in env
    assert env["PATH"] == "/usr/bin"  # non-key vars preserved


@pytest.mark.parametrize(
    "stdout,expected",
    [
        ("https://github.com/x/y/pull/3\n", "https://github.com/x/y/pull/3"),
        ("noise\nhttps://pr/1\ntrailing\n", "https://pr/1"),  # last http line
        ("no url here\n", None),
        ("", None),
    ],
)
def test_extract_pr_url(stdout, expected):
    assert extract_pr_url(stdout) == expected


# ── success path ───────────────────────────────────────────────────────


def test_clean_diff_opens_draft_pr_and_restores_head(tmp_repo):
    head_before = _head(tmp_repo)
    runner, calls = _make_runner(tmp_repo)
    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=_clean_diff(tmp_repo),
        branch="claude/optimize-test-2026-05-29",
        commit_message="optimize test: reward 0.10->0.13",
        pr_title="optimize test prompt",
        pr_body="reward table + gate report",
        subprocess_runner=runner,
        scratch_dir=tmp_repo / ".scratch",
    )
    assert isinstance(result, PRResult)
    assert result.pr_url == "https://example/pr/7"
    assert result.error is None
    assert result.branch == "claude/optimize-test-2026-05-29"

    gh_create = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    assert len(gh_create) == 1
    assert "--draft" in gh_create[0]
    assert "claude/optimize-test-2026-05-29" in gh_create[0]
    assert [c for c in calls if c[:2] == ["git", "push"]], "expected a git push"

    # HEAD restored to the starting commit, but the branch is kept (it's the PR head).
    assert _head(tmp_repo) == head_before
    assert _branch_exists(tmp_repo, "claude/optimize-test-2026-05-29")
    # The commit landed on the branch.
    branch_head = subprocess.run(
        ["git", "rev-parse", "claude/optimize-test-2026-05-29"],
        cwd=tmp_repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert branch_head != head_before


def test_default_scratch_dir_uses_tempfile(tmp_repo):
    """scratch_dir=None should still work (uses a system tempdir for the patch)."""
    runner, _ = _make_runner(tmp_repo)
    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=_clean_diff(tmp_repo),
        branch="b1",
        commit_message="m",
        pr_title="t",
        pr_body="b",
        subprocess_runner=runner,
    )
    assert result.pr_url == "https://example/pr/7"


# ── failure paths ──────────────────────────────────────────────────────


def test_apply_failure_restores_head_and_deletes_branch(tmp_repo):
    head_before = _head(tmp_repo)
    bad_diff = (
        "diff --git a/DOES_NOT_EXIST.md b/DOES_NOT_EXIST.md\n"
        "--- a/DOES_NOT_EXIST.md\n"
        "+++ b/DOES_NOT_EXIST.md\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    runner, calls = _make_runner(tmp_repo)
    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=bad_diff,
        branch="claude/optimize-bad",
        commit_message="m",
        pr_title="t",
        pr_body="b",
        subprocess_runner=runner,
        scratch_dir=tmp_repo / ".scratch",
    )
    assert result.pr_url is None
    assert result.error == "apply"
    # No PR attempt.
    assert not [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    # HEAD restored and the throwaway branch deleted.
    assert _head(tmp_repo) == head_before
    assert not _branch_exists(tmp_repo, "claude/optimize-bad")


def test_gh_failure_restores_head_keeps_pushed_branch(tmp_repo):
    head_before = _head(tmp_repo)
    runner, calls = _make_runner(
        tmp_repo,
        gh_result=subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="gh: boom"),
    )
    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=_clean_diff(tmp_repo),
        branch="claude/optimize-ghfail",
        commit_message="m",
        pr_title="t",
        pr_body="b",
        subprocess_runner=runner,
        scratch_dir=tmp_repo / ".scratch",
    )
    assert result.pr_url is None
    assert result.error == "gh_failed"
    # HEAD restored, but the already-pushed branch is kept for retry/inspection.
    assert _head(tmp_repo) == head_before
    assert _branch_exists(tmp_repo, "claude/optimize-ghfail")


def test_gh_unavailable_filenotfound(tmp_repo):
    runner, _ = _make_runner(tmp_repo, gh_result=FileNotFoundError("gh not installed"))
    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=_clean_diff(tmp_repo),
        branch="b",
        commit_message="m",
        pr_title="t",
        pr_body="b",
        subprocess_runner=runner,
        scratch_dir=tmp_repo / ".scratch",
    )
    assert result.error == "gh_unavailable"
    assert result.pr_url is None


def test_worktree_removed_and_no_scratch_residue_on_apply_failure(tmp_path, tmp_repo):
    """A failed apply must not leak a registered worktree or a wt-* dir."""
    scratch = tmp_path / "scratch"  # deliberately OUTSIDE the repo tree
    bad_diff = (
        "diff --git a/DOES_NOT_EXIST.md b/DOES_NOT_EXIST.md\n"
        "--- a/DOES_NOT_EXIST.md\n"
        "+++ b/DOES_NOT_EXIST.md\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    runner, _ = _make_runner(tmp_repo)
    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=bad_diff,
        branch="claude/optimize-bad2",
        commit_message="m",
        pr_title="t",
        pr_body="b",
        subprocess_runner=runner,
        scratch_dir=scratch,
    )
    assert result.error == "apply"
    assert _worktree_count(tmp_repo) == 1  # only the main checkout remains
    assert not list(scratch.glob("wt-*")), "throwaway worktree dir must be removed"
    assert _status_porcelain(tmp_repo) == ""  # source tree untouched


def test_timeout_during_commit_cleans_up_worktree(tmp_repo):
    """Panel finding A: a TimeoutExpired (or OSError) mid-flow must not
    escape draft_pr_from_diff, and must not skip cleanup — a leaked
    registered worktree would hold the branch and poison future runs."""
    base_runner, _ = _make_runner(tmp_repo)

    def runner(cmd, **kwargs):
        argv = list(cmd)
        if argv[:2] == ["git", "commit"]:
            raise subprocess.TimeoutExpired(cmd, 1)
        return base_runner(cmd, **kwargs)

    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=_clean_diff(tmp_repo),
        branch="claude/wt-timeout",
        commit_message="m",
        pr_title="t",
        pr_body="b",
        subprocess_runner=runner,
        scratch_dir=tmp_repo / ".scratch",
    )
    assert result.pr_url is None
    assert result.error == "commit"
    assert _worktree_count(tmp_repo) == 1, "worktree must be cleaned up even on timeout"
    assert not _branch_exists(tmp_repo, "claude/wt-timeout"), (
        "unpushed branch created this run must be deleted"
    )
    assert _status_porcelain(tmp_repo) == ""


def test_branch_collision_gets_unique_suffix_and_never_rewinds(tmp_repo):
    """Panel finding C: a leaked local branch from a prior attempt must not
    be force-reset (-B would rewind a previously pushed PR head; the
    subsequent non-ff push would then silently drop those fixes). Instead a
    unique per-attempt suffix is used and the leaked branch is untouched."""
    # Leak a branch at the CURRENT commit, then advance main so the leaked
    # branch points at an older commit — a -B would visibly move it.
    subprocess.run(["git", "branch", "claude/collide"], cwd=tmp_repo, check=True)
    leaked_head = subprocess.run(
        ["git", "rev-parse", "claude/collide"],
        cwd=tmp_repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    (tmp_repo / "OTHER.md").write_text("second commit\n")
    subprocess.run(["git", "add", "OTHER.md"], cwd=tmp_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "advance main"], cwd=tmp_repo, check=True)

    runner, calls = _make_runner(tmp_repo)
    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=_clean_diff(tmp_repo),
        branch="claude/collide",
        commit_message="m",
        pr_title="t",
        pr_body="b",
        subprocess_runner=runner,
        scratch_dir=tmp_repo / ".scratch",
    )
    assert result.pr_url == "https://example/pr/7"
    assert result.branch != "claude/collide"
    assert result.branch.startswith("claude/collide-"), (
        "collision must yield a per-attempt suffixed branch"
    )
    # The leaked branch is exactly where it was.
    now_head = subprocess.run(
        ["git", "rev-parse", "claude/collide"],
        cwd=tmp_repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert now_head == leaked_head, "pre-existing branch must never be rewound"
    # The suffixed branch carries the commit, and gh was pointed at it.
    assert _branch_exists(tmp_repo, result.branch)
    gh_create = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    assert len(gh_create) == 1
    head_idx = gh_create[0].index("--head")
    assert gh_create[0][head_idx + 1] == result.branch
    assert _worktree_count(tmp_repo) == 1


# ── worktree isolation: the source checkout is never mutated ───────────


def test_source_checkout_never_mutated_on_success(tmp_repo):
    """The gmk stranding class: all branch/apply/commit work must happen in a
    throwaway worktree. The source repo must stay on its original branch (the
    old implementation left it detached via `git checkout <sha>`), stay clean,
    and end with no registered worktree left behind."""
    runner, _ = _make_runner(tmp_repo)
    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=_clean_diff(tmp_repo),
        branch="claude/wt-success",
        commit_message="m",
        pr_title="t",
        pr_body="b",
        subprocess_runner=runner,
        scratch_dir=tmp_repo / ".scratch",
    )
    assert result.pr_url == "https://example/pr/7"
    assert _current_branch(tmp_repo) == "main", "source repo must never switch branch"
    assert _status_porcelain(tmp_repo) == "", "source repo must end clean"
    assert _worktree_count(tmp_repo) == 1, "throwaway worktree must be removed"
    # The commit landed on the branch and contains the patched content.
    assert _show(tmp_repo, "claude/wt-success", "TARGET.md") == "alpha\nBETA\ngamma\n"


def test_dirty_source_tree_untouched_and_not_committed(tmp_repo):
    """A dirty source checkout (the gmk prod-drift scenario) must (a) not
    break the apply — the worktree is pristine at HEAD — (b) keep its dirt
    exactly as-is (never reverted, never absorbed), and (c) leak none of that
    dirt into the branch commit."""
    diff = _clean_diff(tmp_repo)  # built against clean HEAD

    # Dirty the source AFTER building the diff: modify the very file the
    # patch touches, plus an untracked stray. The old in-place flow would
    # have conflicted on TARGET.md and/or committed junk via `git add -A`.
    (tmp_repo / "TARGET.md").write_text("alpha\nbeta\ngamma\nLOCAL-DRIFT\n")
    (tmp_repo / "junk.txt").write_text("stray uncommitted file\n")

    runner, _ = _make_runner(tmp_repo)
    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=diff,
        branch="claude/wt-dirty",
        commit_message="m",
        pr_title="t",
        pr_body="b",
        subprocess_runner=runner,
        scratch_dir=tmp_repo / ".scratch",
    )
    assert result.pr_url == "https://example/pr/7"
    assert result.error is None

    # (b) source dirt preserved verbatim — not committed, not checked out over.
    assert (tmp_repo / "TARGET.md").read_text() == "alpha\nbeta\ngamma\nLOCAL-DRIFT\n"
    assert (tmp_repo / "junk.txt").read_text() == "stray uncommitted file\n"
    assert _current_branch(tmp_repo) == "main"

    # (c) the branch commit holds the patch applied to HEAD — no drift, no junk.
    assert _show(tmp_repo, "claude/wt-dirty", "TARGET.md") == "alpha\nBETA\ngamma\n"
    tree = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "claude/wt-dirty"],
        cwd=tmp_repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "junk.txt" not in tree

    # No worktree left registered.
    assert _worktree_count(tmp_repo) == 1


def test_no_url_when_gh_stdout_blank(tmp_repo):
    runner, _ = _make_runner(
        tmp_repo, gh_result=subprocess.CompletedProcess(["gh"], 0, stdout="\n", stderr="")
    )
    result = draft_pr_from_diff(
        repo_dir=tmp_repo,
        diff=_clean_diff(tmp_repo),
        branch="b",
        commit_message="m",
        pr_title="t",
        pr_body="b",
        subprocess_runner=runner,
        scratch_dir=tmp_repo / ".scratch",
    )
    assert result.error == "no_url"
    assert result.pr_url is None
