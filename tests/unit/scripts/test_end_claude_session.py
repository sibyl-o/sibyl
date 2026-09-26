"""#2347: end-claude-session.sh must not re-create a squash-merged branch on origin.

After a squash merge GitHub deletes the remote branch, ``@{u}`` stops resolving, and the
script counted the WHOLE history as unpushed, so its ``git push -u origin HEAD``
re-created the merged branch. It now asks GitHub first: a MERGED or CLOSED PR whose head
is the local tip (or a descendant of it) needs no push. When GitHub cannot be asked, it
refuses rather than guesses.

Each test runs the REAL script (copied into a scratch repo, whose layout it derives its
paths from) against a real bare ``origin`` repo, with a fake ``gh`` on PATH that records
its arguments and answers with canned rows. HOME and XDG_CONFIG_HOME point at the scratch
dir, so neither the user's git config (hooks) nor the session registry is touched.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "end-claude-session.sh"
TAG = "wt"
BRANCH = f"claude/{TAG}"


def _env(tmp: Path, path: str) -> dict[str, str]:
    return {
        "PATH": path,
        "HOME": str(tmp / "home"),
        "XDG_CONFIG_HOME": str(tmp / "home" / ".config"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "GH_LOG": str(tmp / "gh.log"),
        "GH_ROWS": str(tmp / "gh.rows"),
        "GH_RC": "0",
    }


def _git(env: dict[str, str], cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert p.returncode == 0, (args, p.stderr)
    return p.stdout.strip()


class Fixture:
    """A main repo with the real script, a bare origin, and the session worktree."""

    def __init__(self, tmp: Path, *, gh: bool = True) -> None:
        self.tmp = tmp
        (tmp / "home").mkdir()
        self.bin = tmp / "bin"
        self.bin.mkdir()
        if gh:
            fake = self.bin / "gh"
            fake.write_text(
                "#!/usr/bin/env bash\n"
                'printf "%s\\n" "$*" >> "$GH_LOG"\n'
                'if [ "$1 $2" = "pr list" ]; then cat "$GH_ROWS" 2>/dev/null; exit "$GH_RC"; fi\n'
                "exit 0\n"
            )
            fake.chmod(0o755)
        self.env = _env(tmp, f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        self.origin = tmp / "origin.git"
        _git(self.env, tmp, "init", "--bare", "-b", "main", str(self.origin))
        self.main = tmp / "sibyl"
        self.main.mkdir()
        _git(self.env, self.main, "init", "-b", "main")
        (self.main / "scripts").mkdir()
        shutil.copy2(SCRIPT, self.main / "scripts" / SCRIPT.name)
        _git(self.env, self.main, "add", ".")
        _git(self.env, self.main, "commit", "-m", "base")
        _git(self.env, self.main, "remote", "add", "origin", str(self.origin))
        _git(self.env, self.main, "push", "-u", "origin", "main")
        self.wt = tmp / f"sibyl-{TAG}"
        _git(self.env, self.main, "worktree", "add", "-b", BRANCH, str(self.wt))

    def commit(self, name: str) -> str:
        (self.wt / name).write_text(name)
        _git(self.env, self.wt, "add", name)
        _git(self.env, self.wt, "commit", "-m", name)
        return _git(self.env, self.wt, "rev-parse", "HEAD")

    def push_then_delete_remotely(self) -> None:
        """What a squash merge leaves: the branch was pushed, GitHub deleted it."""
        _git(self.env, self.wt, "push", "-u", "origin", BRANCH)
        _git(self.env, self.origin, "branch", "-D", BRANCH)
        _git(self.env, self.wt, "fetch", "--prune", "origin")
        p = subprocess.run(["git", "rev-parse", "--verify", "@{u}"], cwd=self.wt, env=self.env,
                           capture_output=True, text=True)  # fmt: skip
        assert p.returncode != 0, "precondition: the upstream no longer resolves"

    def rows(self, *lines: str, rc: int = 0) -> None:
        (self.tmp / "gh.rows").write_text("".join(f"{ln}\n" for ln in lines))
        self.env["GH_RC"] = str(rc)

    def run(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(self.main / "scripts" / SCRIPT.name), TAG], cwd=self.main,
                              env=self.env, capture_output=True, text=True, timeout=120)  # fmt: skip

    def on_origin(self) -> str | None:
        p = subprocess.run(["git", "rev-parse", "--verify", f"refs/heads/{BRANCH}"], cwd=self.origin,
                           env=self.env, capture_output=True, text=True)  # fmt: skip
        return p.stdout.strip() if p.returncode == 0 else None

    def local_branch(self) -> bool:
        return bool(_git(self.env, self.main, "branch", "--list", BRANCH))

    def gh_calls(self) -> list[str]:
        log = self.tmp / "gh.log"
        return log.read_text().splitlines() if log.exists() else []


# ── RED: a squash-merged branch is not re-created ─────────────────────────────────


def test_a_merged_pr_at_the_tip_is_not_pushed_again(tmp_path):
    """RED on ca9154b56: the script pushed, re-creating the merged branch on origin."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.rows(f"MERGED {tip}")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None, "the merged branch must not come back"
    assert not f.wt.exists(), "the worktree is still removed"
    assert not f.local_branch(), "a merged branch's local ref is deleted: its work is on main"
    assert "nothing to push" in p.stdout
    (call,) = [c for c in f.gh_calls() if c.startswith("pr list")]
    assert (
        f"--head {BRANCH}" in call and "--state all" in call and "--json state,headRefOid" in call
    )


def test_a_tip_behind_the_merged_head_is_not_pushed_either(tmp_path):
    """The local tip is an ANCESTOR of the merged PR's head (the PR moved on, e.g. a
    fixup pushed from elsewhere): its work is contained in what merged."""
    f = Fixture(tmp_path)
    old = f.commit("a.txt")
    head = f.commit("b.txt")
    f.push_then_delete_remotely()
    _git(f.env, f.wt, "reset", "--hard", old)
    f.rows(f"MERGED {head}")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None


def test_a_closed_pr_at_the_tip_is_not_pushed_and_the_branch_is_kept(tmp_path):
    """CLOSED unmerged: deliberately abandoned, so no push. The work is NOT on main, so
    the local ref stays."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.rows(f"CLOSED {tip}")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None
    assert f.local_branch(), "an unmerged branch's work is kept locally"


def test_when_gh_cannot_answer_it_refuses_and_changes_nothing(tmp_path):
    """Fail CLOSED: no push, a reason, a non-zero exit, and the worktree is still there."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    f.push_then_delete_remotely()
    f.rows("gh: not logged in", rc=1)
    p = f.run()
    assert p.returncode != 0
    assert "gh pr list failed" in p.stderr
    assert f.on_origin() is None and f.wt.exists() and f.local_branch()


def test_without_gh_on_path_it_refuses(tmp_path):
    f = Fixture(tmp_path, gh=False)
    f.commit("a.txt")
    f.push_then_delete_remotely()
    real_gh = shutil.which("gh", path=os.environ["PATH"])
    if real_gh is not None:
        # A PATH without gh: the tools the script needs, linked one by one.
        only = tmp_path / "only"
        only.mkdir()
        for tool in ("bash", "git", "dirname", "basename", "rm", "mv", "mktemp", "cat", "jq"):
            found = shutil.which(tool)
            if found:
                (only / tool).symlink_to(found)
        f.env["PATH"] = str(only)
    p = f.run()
    assert p.returncode != 0
    assert "gh not on PATH" in p.stderr
    assert f.on_origin() is None and f.wt.exists()


def test_a_merged_head_this_clone_has_never_seen_refuses(tmp_path):
    """The PR's head is not a local commit, so whether the tip is contained in it cannot
    be decided here: refuse rather than push."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    f.push_then_delete_remotely()
    f.rows("MERGED " + "f" * 40)
    p = f.run()
    assert p.returncode != 0
    assert "not in this clone" in p.stderr
    assert f.on_origin() is None and f.wt.exists()


# ── CONTROLS: what the script already did right, it still does ─────────────────────


def test_control_a_branch_never_pushed_is_pushed(tmp_path):
    """MUST SURVIVE (passes on ca9154b56). No upstream, no PR: genuinely unpushed work."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.rows()
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip
    assert not f.local_branch(), "deleted once origin holds it"


def test_control_commits_after_the_merged_head_are_pushed(tmp_path):
    """MUST SURVIVE. The PR merged at an OLDER commit; the tip has work after it."""
    f = Fixture(tmp_path)
    merged = f.commit("a.txt")
    f.push_then_delete_remotely()
    tip = f.commit("b.txt")
    f.rows(f"MERGED {merged}")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip


def test_control_an_open_pr_with_its_branch_gone_is_pushed(tmp_path):
    """MUST SURVIVE. An OPEN PR whose remote branch is gone: pushing restores it."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.rows(f"OPEN {tip}")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip


def test_control_an_up_to_date_upstream_asks_nobody(tmp_path):
    """MUST SURVIVE. With a live upstream the script never asks GitHub."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip and not f.local_branch()
    assert f.gh_calls() == []


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_merged_or_closed_pr_elsewhere_in_the_list_still_counts(tmp_path, state):
    """Several PRs for one branch name: any MERGED/CLOSED one at the tip decides."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.rows("OPEN " + "e" * 40, f"{state} {tip}")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None
