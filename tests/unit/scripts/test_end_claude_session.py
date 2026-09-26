"""#2347: end-claude-session.sh must not re-create a squash-merged branch on origin.

After a squash merge GitHub deletes the remote branch, ``@{u}`` stops resolving, and the
script counted the WHOLE history as unpushed, so its ``git push -u origin HEAD``
re-created the merged branch. It now asks GitHub first:
- a MERGED or CLOSED PR whose head is the local tip (or a descendant of it) needs no
  push;
- a branch with no commits beyond origin/main needs neither gh nor a push;
- a stale ``@{u}`` (fetch.prune is unset) is confirmed with ``git ls-remote`` before
  a push;
- when GitHub or origin cannot be asked, it refuses (exit 1) rather than guesses.

Each test runs the REAL script (copied into a scratch repo, whose layout it derives its
paths from) against a real bare ``origin`` repo. The fake ``gh`` on PATH honours gh's
real contract, so a broken projection fails a test instead of silently pushing:
- it emits gh's JSON for ``--json``;
- it applies the caller's ``--jq`` with the REAL ``jq``;
- it honours ``--head``, ``--state`` (default ``open``) and ``--limit`` (default 30);
- it writes its errors to stderr.

HOME and XDG_CONFIG_HOME point at the scratch dir, so neither the user's git config
(hooks) nor the session registry is touched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "end-claude-session.sh"
TAG = "wt"
BRANCH = f"claude/{TAG}"

#: The fake gh: a small Python program speaking gh's contract for the two calls the
#: script makes. Arguments are logged one call per line.
FAKE_GH = r"""#!/usr/bin/env python3
import json, os, subprocess, sys

args = sys.argv[1:]
with open(os.environ["GH_LOG"], "a") as fh:
    fh.write(" ".join(args) + "\n")
rc = int(os.environ.get("GH_RC", "0"))
if rc:
    sys.stderr.write(os.environ.get("GH_ERR", "gh: error") + "\n")
    sys.exit(rc)
if args[:2] == ["pr", "list"]:
    opts, i = {}, 2
    while i < len(args):
        if args[i].startswith("--") and i + 1 < len(args):
            opts[args[i]] = args[i + 1]
            i += 2
        else:
            i += 1
    try:
        prs = json.load(open(os.environ["GH_PRS"]))
    except FileNotFoundError:
        prs = []
    rows = [p for p in prs if p["headRefName"] == opts.get("--head", p["headRefName"])]
    state = opts.get("--state", "open")
    if state != "all":
        rows = [p for p in rows if p["state"].lower() == state]
    rows = rows[: int(opts.get("--limit", "30"))]
    if "--json" in opts:
        fields = opts["--json"].split(",")
        unknown = [f for f in fields if f not in {"state", "headRefOid", "headRefName", "number"}]
        if unknown:
            sys.stderr.write(f"Unknown JSON field: {unknown[0]!r}\n")
            sys.exit(1)
        rows = [{f: p[f] for f in fields} for p in rows]
    out = json.dumps(rows)
    if "--jq" in opts:
        p = subprocess.run(["jq", "-r", opts["--jq"]], input=out, capture_output=True, text=True)
        if p.returncode:
            sys.stderr.write(p.stderr)
            sys.exit(1)
        sys.stdout.write(p.stdout)
    else:
        sys.stdout.write(out + "\n")
    sys.exit(0)
if args[:2] == ["pr", "create"]:
    print("https://github.com/o/r/pull/1")
    sys.exit(0)
sys.exit(0)
"""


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
        "GH_PRS": str(tmp / "gh.prs.json"),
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
            fake.write_text(FAKE_GH)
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

    def push_then_delete_remotely(self, *, prune: bool = True) -> None:
        """What a squash merge leaves: the branch was pushed, GitHub deleted it.
        ``prune=False`` leaves the local tracking ref STALE (fetch.prune unset)."""
        _git(self.env, self.wt, "push", "-u", "origin", BRANCH)
        _git(self.env, self.origin, "branch", "-D", BRANCH)
        if prune:
            _git(self.env, self.wt, "fetch", "--prune", "origin")
        p = subprocess.run(["git", "rev-parse", "--verify", "@{u}"], cwd=self.wt, env=self.env,
                           capture_output=True, text=True)  # fmt: skip
        assert (p.returncode != 0) is prune, "precondition: the upstream resolves iff not pruned"

    def prs(self, *rows: tuple[str, str], head: str = BRANCH) -> None:
        """The PRs GitHub knows, newest first: (state, head oid) for branch ``head``."""
        path = self.tmp / "gh.prs.json"
        existing: list[dict[str, Any]] = json.loads(path.read_text()) if path.exists() else []
        existing += [
            {"number": len(existing) + i + 1, "headRefName": head, "state": s, "headRefOid": oid}
            for i, (s, oid) in enumerate(rows)
        ]
        path.write_text(json.dumps(existing))

    def gh_fails(self, err: str, rc: int = 1) -> None:
        self.env["GH_RC"] = str(rc)
        self.env["GH_ERR"] = err

    def without_gh(self) -> None:
        """A PATH without gh: the tools the script needs, linked one by one."""
        only = self.tmp / "only"
        only.mkdir()
        for tool in ("bash", "git", "dirname", "basename", "rm", "mv", "mktemp", "cat", "jq"):
            found = shutil.which(tool)
            if found:
                (only / tool).symlink_to(found)
        self.env["PATH"] = str(only)

    def run(self, *flags: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(self.main / "scripts" / SCRIPT.name), TAG, *flags],
                              cwd=self.main, env=self.env, capture_output=True, text=True,
                              timeout=120)  # fmt: skip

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
    """RED on c3b78b81a: the script pushed, re-creating the merged branch on origin."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(("MERGED", tip))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None, "the merged branch must not come back"
    assert not f.wt.exists(), "the worktree is still removed"
    assert not f.local_branch(), "a merged branch's local ref is deleted"
    assert "nothing to push" in p.stdout and "(its PR merged)" in p.stdout


def test_a_tip_behind_the_merged_head_is_not_pushed_either(tmp_path):
    """The local tip is an ANCESTOR of the merged PR's head (the PR moved on, e.g. a
    fixup pushed from elsewhere): its work is contained in what merged."""
    f = Fixture(tmp_path)
    old = f.commit("a.txt")
    head = f.commit("b.txt")
    f.push_then_delete_remotely()
    _git(f.env, f.wt, "reset", "--hard", old)
    f.prs(("MERGED", head))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None
    assert not f.local_branch() and "nothing to push" in p.stdout


def test_a_closed_pr_at_the_tip_is_not_pushed_and_the_branch_is_kept(tmp_path):
    """CLOSED unmerged: deliberately abandoned, so no push. The work is NOT merged, so
    the local ref stays, and the session still ends."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(("CLOSED", tip))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None
    assert f.local_branch(), "an unmerged branch's work is kept locally"
    assert "kept (its PR was closed unmerged)" in p.stdout
    assert "no upstream" not in p.stderr, "no contradictory 'push it manually' warning"
    assert not f.wt.exists() and "session 'wt' ended" in p.stdout


def test_a_tip_behind_a_closed_head_is_not_pushed(tmp_path):
    f = Fixture(tmp_path)
    old = f.commit("a.txt")
    head = f.commit("b.txt")
    f.push_then_delete_remotely()
    _git(f.env, f.wt, "reset", "--hard", old)
    f.prs(("CLOSED", head))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None and f.local_branch()


@pytest.mark.parametrize("order", [("CLOSED", "MERGED"), ("MERGED", "CLOSED")])
def test_merged_wins_over_closed_in_either_order(tmp_path, order):
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(*[(s, tip) for s in order])
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None and not f.local_branch() and "(its PR merged)" in p.stdout


def test_a_landed_pr_older_than_the_default_page_is_still_found(tmp_path):
    """--limit 100: gh returns 30 PRs by default, so a MERGED PR behind 30 newer ones for
    the same head would be cut off, and the branch pushed."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(*[("OPEN", "e" * 40)] * 30, ("MERGED", tip))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None


def test_prs_of_other_branches_do_not_count(tmp_path):
    """--head scopes the query: a MERGED PR of ANOTHER branch at this tip decides nothing."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(("MERGED", tip), head="claude/other")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip, "no landed PR for this branch: its work is pushed"


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_pr_flag_on_a_landed_branch_neither_pushes_nor_creates(tmp_path, state):
    """In a TTY `gh pr create` offers to push the head branch: the re-creation itself."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs((state, tip))
    p = f.run("--pr")
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None
    assert not [c for c in f.gh_calls() if c.startswith("pr create")]
    assert f"--pr: its PR already {state.lower()}; skipping" in p.stdout


def test_merged_with_keep_branch_keeps_the_ref(tmp_path):
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(("MERGED", tip))
    p = f.run("--keep-branch")
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None and f.local_branch()


# ── the stale upstream (fetch.prune unset) ─────────────────────────────────────────


def test_a_stale_upstream_with_commits_asks_github_first(tmp_path):
    """The tracking ref outlived the merged branch: `@{u}` resolves and one commit is
    "ahead" of it, but the tip is the merged PR's head (pushed from elsewhere). The
    script confirms the branch with ls-remote, finds it gone, and asks GitHub."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    f.push_then_delete_remotely(prune=False)
    tip = f.commit("b.txt")
    f.prs(("MERGED", tip))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "upstream is gone from origin" in p.stdout
    assert f.on_origin() is None, "not re-created through a stale @{u}"
    assert [c for c in f.gh_calls() if c.startswith("pr list")]


def test_an_unreachable_origin_refuses_rather_than_reading_gone(tmp_path):
    f = Fixture(tmp_path)
    f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    f.commit("b.txt")
    _git(f.env, f.main, "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))
    p = f.run()
    assert p.returncode == 1
    assert "cannot tell whether origin still has" in p.stderr
    assert f.wt.exists() and f.local_branch() and f.gh_calls() == []


def test_control_a_live_upstream_with_commits_pushes_without_gh(tmp_path):
    """MUST SURVIVE. The remote branch exists (ls-remote exit 0): push, never ask gh."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    tip = f.commit("b.txt")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip and f.gh_calls() == []


# ── refusals: fail closed, exit exactly 1, change nothing ──────────────────────────


def test_when_gh_cannot_answer_it_refuses_with_gh_s_reason(tmp_path):
    """gh's error goes to stderr; the refusal still carries it (the `2>&1`)."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    f.push_then_delete_remotely()
    f.gh_fails("HTTP 401: Bad credentials (https://api.github.com/graphql)")
    p = f.run()
    assert p.returncode == 1
    assert "gh pr list failed" in p.stderr and "Bad credentials" in p.stderr
    assert f.on_origin() is None and f.wt.exists() and f.local_branch()


def test_without_gh_on_path_it_refuses(tmp_path):
    f = Fixture(tmp_path, gh=False)
    f.commit("a.txt")
    f.push_then_delete_remotely()
    f.without_gh()
    p = f.run()
    assert p.returncode == 1
    assert "gh not on PATH" in p.stderr
    assert f.on_origin() is None and f.wt.exists()


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_landed_head_this_clone_has_never_seen_refuses(tmp_path, state):
    """The PR's head is not a local commit, so whether the tip is contained in it cannot
    be decided here: refuse rather than push."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs((state, "f" * 40))
    p = f.run()
    assert p.returncode == 1
    assert "not in this clone" in p.stderr
    assert f.on_origin() is None and f.wt.exists()


def test_a_dirty_worktree_aborts_before_anything(tmp_path):
    f = Fixture(tmp_path)
    f.commit("a.txt")
    (f.wt / "a.txt").write_text("edited")
    p = f.run()
    assert p.returncode == 1 and "uncommitted changes" in p.stderr
    assert f.on_origin() is None and f.wt.exists() and f.gh_calls() == []


# ── CONTROLS: what the script already did right, it still does ─────────────────────


def test_control_a_branch_never_pushed_is_pushed(tmp_path):
    """MUST SURVIVE (passes on c3b78b81a). No upstream, no PR: genuinely unpushed work."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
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
    f.prs(("MERGED", merged))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip


def test_control_an_open_pr_with_its_branch_gone_is_pushed(tmp_path):
    """MUST SURVIVE. An OPEN PR whose remote branch is gone: pushing restores it."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(("OPEN", tip))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip


def test_control_an_up_to_date_upstream_asks_nobody(tmp_path):
    """MUST SURVIVE. With a live upstream and nothing ahead, the script asks no one."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip and not f.local_branch()
    assert f.gh_calls() == []


def test_control_pr_flag_on_unlanded_work_still_creates(tmp_path):
    """MUST SURVIVE. --pr on a never-pushed branch with work: pushed, then the PR opened."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    p = f.run("--pr")
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip
    assert [c for c in f.gh_calls() if c.startswith("pr create")]


def test_an_empty_session_without_gh_ends_cleanly(tmp_path):
    """No commits beyond origin/main: no work to preserve, so neither gh nor a push is
    needed (RED on c3b78b81a: the whole-history count asked gh, and refused)."""
    f = Fixture(tmp_path, gh=False)
    f.without_gh()
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "no commits beyond origin/main" in p.stdout
    assert f.on_origin() is None and not f.wt.exists() and not f.local_branch()


def test_the_session_is_deregistered_and_its_marker_does_not_block_removal(tmp_path):
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    (f.wt / ".claude-session.json").write_text("{}")
    reg = tmp_path / "home" / ".claude" / "plans" / "active-sessions.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"sessions": [{"id": TAG}, {"id": "other"}]}))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip and not f.wt.exists()
    assert json.loads(reg.read_text()) == {"sessions": [{"id": "other"}]}
