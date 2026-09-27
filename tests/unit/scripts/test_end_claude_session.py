"""#2347: end-claude-session.sh must not re-create a squash-merged branch on origin.

After a squash merge GitHub deletes the remote branch, ``@{u}`` stops resolving, and the
script counted the WHOLE history as unpushed, so its ``git push -u origin HEAD``
re-created the merged branch. It now asks GitHub first:
- a MERGED or CLOSED PR whose head is the local tip (or a descendant of it) needs no
  push;
- a branch with no commits beyond origin/main needs neither gh nor a push;
- what origin holds is read from ORIGIN, once (``git ls-remote`` of the full
  ``refs/heads/<branch>`` and ``refs/heads/main``, and only a line naming a ref exactly
  counts), never from a tracking ref: ``@{u}`` and ``origin/main`` can be STALE either
  way, and a new session's ``@{u}`` is origin/main anyway;
- a branch on origin is counted against origin's tip of it, one not on origin against
  origin's main; a tip the clone lacks is fetched first, or it refuses;
- a push origin refuses (a diverged branch) exits 1 before the teardown;
- a detached HEAD (a paused rebase, a checkout of a commit) refuses before anything is
  asked, and ``--pr`` counts against origin's live main too;
- ``--pr`` asks GitHub even for a live branch, and opens nothing for a landed PR;
- when GitHub or origin cannot be asked, it refuses (exit 1) rather than guesses.

Each test runs the REAL script (copied into a scratch repo, whose layout it derives its
paths from) against a real bare ``origin`` repo. The fake ``gh`` on PATH honours real
gh 2.101.0's contract (each error string below was read from that binary), so a broken
projection fails a test instead of silently pushing, and a spelling real gh accepts is
never killed falsely:
- flags parse as pflag does: ``--flag value``, ``--flag=value``, the short aliases, and
  booleans; an unknown flag or subcommand exits 1;
- ``pr list`` emits gh's JSON for ``--json`` and applies ``--jq`` with the REAL ``jq``;
  ``--jq`` without ``--json`` is refused;
- it honours ``--head``, ``--state`` (default ``open``; case-insensitive; ``closed``
  includes MERGED, as real gh's does) and ``--limit`` (default 30; below 1 refused);
- ``pr create`` refuses without ``--title`` and ``--body`` (no TTY here);
- every call's argv is logged as one JSON line, and errors go to stderr.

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
ENDED = f"═══ session '{TAG}' ended ═══"

#: The fake gh: a small Python program speaking gh's contract for the two calls the
#: script makes.
FAKE_GH = r"""#!/usr/bin/env python3
import json, os, shutil, subprocess, sys

args = sys.argv[1:]
with open(os.environ["GH_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
rc = int(os.environ.get("GH_RC", "0"))
if rc:
    sys.stderr.write(os.environ.get("GH_ERR", "gh: error") + "\n")
    sys.exit(rc)


def die(msg):
    sys.stderr.write(msg + "\n")
    sys.exit(1)


def parse(argv, values, bools, aliases):
    opts, i = {}, 0
    while i < len(argv):
        raw = argv[i]
        name, eq, val = raw.partition("=")
        name = aliases.get(name, name)
        if name in values:
            if not eq:
                if i + 1 >= len(argv):
                    die(f"flag needs an argument: {raw}")
                i += 1
                val = argv[i]
            opts[name] = val
        elif name in bools and (not eq or val in ("true", "false")):
            opts[name] = val != "false"
        elif raw.startswith("-"):
            die(f"unknown flag: {raw}")
        else:
            die(f"unexpected argument: {raw!r}")
        i += 1
    return opts


if args[:2] == ["pr", "list"]:
    opts = parse(args[2:], {"--head", "--state", "--limit", "--json", "--jq"}, {"--draft"},
                 {"-H": "--head", "-s": "--state", "-L": "--limit", "-q": "--jq", "-d": "--draft"})
    if "--jq" in opts and "--json" not in opts:
        die("cannot use `--jq` without specifying `--json`")
    state = opts.get("--state", "open").lower()
    wanted = {"open": {"OPEN"}, "closed": {"CLOSED", "MERGED"}, "merged": {"MERGED"},
              "all": {"OPEN", "CLOSED", "MERGED"}}.get(state)
    if wanted is None:
        die(f'invalid argument "{opts["--state"]}" for "-s, --state" flag: '
            "valid values are {open|closed|merged|all}")
    try:
        limit = int(opts.get("--limit", "30"))
    except ValueError:
        die(f'invalid argument "{opts["--limit"]}" for "-L, --limit" flag')
    if limit < 1:
        die(f"invalid value for --limit: {limit}")
    try:
        prs = json.load(open(os.environ["GH_PRS"]))
    except FileNotFoundError:
        prs = []
    rows = [p for p in prs if p["headRefName"] == opts.get("--head", p["headRefName"])]
    rows = [p for p in rows if p["state"] in wanted][:limit]
    if "--json" in opts:
        fields = opts["--json"].split(",")
        unknown = [f for f in fields if f not in {"state", "headRefOid", "headRefName", "number"}]
        if unknown:
            die(f"Unknown JSON field: {unknown[0]!r}")
        rows = [{f: p[f] for f in fields} for p in rows]
    out = json.dumps(rows)
    if "--jq" in opts:
        if shutil.which("jq") is None:
            sys.stderr.write("fake gh: the real jq is not on PATH\n")
            sys.exit(97)
        p = subprocess.run(["jq", "-r", opts["--jq"]], input=out, capture_output=True, text=True)
        if p.returncode:
            die(p.stderr.rstrip())
        sys.stdout.write(p.stdout)
    else:
        sys.stdout.write(out + "\n")
    sys.exit(0)
if args[:2] == ["pr", "create"]:
    opts = parse(args[2:], {"--title", "--body", "--base", "--head", "--body-file"},
                 {"--draft", "--fill", "--fill-first", "--fill-verbose"},
                 {"-t": "--title", "-b": "--body", "-B": "--base", "-H": "--head",
                  "-F": "--body-file", "-d": "--draft", "-f": "--fill"})
    fill = any(opts.get(f) for f in ("--fill", "--fill-first", "--fill-verbose"))
    if not fill and not ("--title" in opts and ("--body" in opts or "--body-file" in opts)):
        die("must provide `--title` and `--body` (or `--fill` or `fill-first` or "
            "`--fillverbose`) when not running interactively")
    print("https://github.com/o/r/pull/1")
    sys.exit(0)
die(f'unknown command "{" ".join(args)}" for "gh"')
"""

#: The tools the script runs, for a PATH without gh.
TOOLS = ("bash", "git", "dirname", "basename", "rm", "mv", "mktemp", "cat", "jq")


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
    """A main repo with the real script, a bare origin, and the session worktree.

    ``session=True`` is the layout new-claude-session.sh makes: the branch starts at
    ``origin/main`` and so TRACKS it (``@{u}`` = origin/main). The default starts at the
    local main with no upstream."""

    def __init__(self, tmp: Path, *, gh: bool = True, session: bool = False) -> None:
        assert shutil.which("jq"), "the fake gh applies --jq with the REAL jq: install jq"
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
        start = ("origin/main",) if session else ()
        _git(self.env, self.main, "worktree", "add", "-b", BRANCH, str(self.wt), *start)
        upstream = subprocess.run(["git", "rev-parse", "--abbrev-ref", "@{u}"], cwd=self.wt,
                                  env=self.env, capture_output=True, text=True).stdout.strip()  # fmt: skip
        assert upstream == ("origin/main" if session else ""), (
            f"precondition: @{{u}} = {upstream!r}"
        )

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

    def move_origin_to_a_commit_only_it_has(self, parent: str, name: str) -> str:
        """Point origin's branch at a new child of ``parent`` made IN origin, so this
        clone has never seen it and its tracking ref is stale."""
        oid = _git(
            self.env, self.origin, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", name
        )
        _git(self.env, self.origin, "update-ref", f"refs/heads/{BRANCH}", oid)
        return oid

    def has_commit(self, oid: str) -> bool:
        return subprocess.run(["git", "cat-file", "-e", f"{oid}^{{commit}}"], cwd=self.main,
                              env=self.env, capture_output=True).returncode == 0  # fmt: skip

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
        for tool in TOOLS:
            found = shutil.which(tool)
            assert found, f"{tool} is not on PATH: the gh-less PATH would be incomplete"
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

    def gh_calls(self) -> list[list[str]]:
        log = self.tmp / "gh.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def gh(self, sub: str) -> list[list[str]]:
        """The logged ``gh pr <sub>`` calls, each its full argv."""
        return [c for c in self.gh_calls() if c[:2] == ["pr", sub]]

    def ended(self, p: subprocess.CompletedProcess[str]) -> None:
        """The teardown ran to its end: the worktree is gone and the last line printed."""
        assert not self.wt.exists(), "the worktree is removed"
        assert p.stdout.rstrip().endswith(ENDED), p.stdout


# ── the fake gh keeps real gh's contract ────────────────────────────────────────────


def _fake(tmp_path: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    f = Fixture(tmp_path)
    return subprocess.run([str(f.bin / "gh"), *argv], env=f.env, capture_output=True, text=True)


@pytest.mark.parametrize(
    "argv, err",
    [
        (["pr", "list", "--jq", "."], "cannot use `--jq` without specifying `--json`"),
        (["pr", "list", "--state", "bogus"], 'invalid argument "bogus" for "-s, --state" flag'),
        (["pr", "list", "--limit", "0"], "invalid value for --limit: 0"),
        (["pr", "list", "--bogus"], "unknown flag: --bogus"),
        (["pr", "bogus"], 'unknown command "pr bogus" for "gh"'),
        (["pr", "create", "--draft", "--title", "t"], "must provide `--title` and `--body`"),
    ],
    ids=["jq-without-json", "bad-state", "limit-0", "unknown-flag", "unknown-command", "no-body"],
)
def test_the_fake_gh_refuses_what_real_gh_refuses(tmp_path, argv, err):
    p = _fake(tmp_path, *argv)
    assert p.returncode == 1 and err in p.stderr, (p.returncode, p.stderr)


def test_the_fake_gh_accepts_every_spelling_real_gh_accepts(tmp_path):
    """``--flag=value``, the short aliases and an upper-case state: real gh 2.101.0 takes
    each of these, so a mutant spelling one of them is not a behaviour change."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.prs(("MERGED", tip))
    jq = '.[] | "\\(.state) \\(.headRefOid)"'
    for argv in (
        [
            "--head",
            BRANCH,
            "--state",
            "all",
            "--limit",
            "100",
            "--json",
            "state,headRefOid",
            "--jq",
            jq,
        ],
        [f"--head={BRANCH}", "--state=ALL", "--limit=100", "--json=state,headRefOid", f"--jq={jq}"],
        ["-H", BRANCH, "-s", "closed", "-L", "100", "--json", "state,headRefOid", "-q", jq],
    ):
        p = subprocess.run([str(f.bin / "gh"), "pr", "list", *argv], env=f.env,
                           capture_output=True, text=True)  # fmt: skip
        assert (p.returncode, p.stdout) == (0, f"MERGED {tip}\n"), (argv, p.stderr)


@pytest.mark.parametrize(("limit", "rows"), [((), 30), (("--limit", "5"), 5), (("-L", "100"), 31)])
def test_the_fake_gh_pages_as_real_gh_does(tmp_path, limit, rows):
    """30 rows by default, else ``--limit``: without this the fake could return every
    row and a too-small ``--limit`` in the script would never be seen."""
    f = Fixture(tmp_path)
    f.prs(*[("OPEN", "e" * 40)] * 31)
    argv = ["pr", "list", "--head", BRANCH, "--state", "all", *limit, "--json", "state"]
    p = subprocess.run([str(f.bin / "gh"), *argv], env=f.env, capture_output=True, text=True)
    assert p.returncode == 0 and len(json.loads(p.stdout)) == rows, p.stderr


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
    assert not f.local_branch(), "a merged branch's local ref is deleted"
    assert "nothing to push" in p.stdout and "(its PR merged)" in p.stdout
    f.ended(p)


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
    f.ended(p)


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
    f.ended(p)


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
    f.ended(p)


@pytest.mark.parametrize("order", [("CLOSED", "MERGED"), ("MERGED", "CLOSED")])
def test_merged_wins_over_closed_in_either_order(tmp_path, order):
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(*[(s, tip) for s in order])
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None and not f.local_branch() and "(its PR merged)" in p.stdout
    f.ended(p)


def test_a_landed_pr_at_the_last_row_of_the_page_is_still_found(tmp_path):
    """--limit 100: gh returns 30 PRs by default. The MERGED PR is row 100, behind 99
    newer ones for the same head, so any limit below 100 cuts it off and pushes."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(*[("OPEN", "e" * 40)] * 99, ("MERGED", tip))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None
    f.ended(p)


def test_prs_of_other_branches_do_not_count(tmp_path):
    """--head scopes the query: a MERGED PR of ANOTHER branch at this tip decides nothing."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(("MERGED", tip), head="claude/other")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip, "no landed PR for this branch: its work is pushed"
    f.ended(p)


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
    assert not f.gh("create")
    assert f"--pr: its PR already {state.lower()}; skipping" in p.stdout
    f.ended(p)


def test_merged_with_keep_branch_keeps_the_ref(tmp_path):
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(("MERGED", tip))
    p = f.run("--keep-branch")
    assert p.returncode == 0, p.stderr
    assert f.on_origin() is None and f.local_branch()
    assert "--keep-branch: local branch" in p.stdout
    f.ended(p)


# ── the stale upstream (fetch.prune unset) ─────────────────────────────────────────


@pytest.mark.parametrize("flags", [(), ("--pr",)], ids=["plain", "pr"])
@pytest.mark.parametrize("extra", [0, 1], ids=["ahead0", "ahead1"])
@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_stale_upstream_is_confirmed_whatever_is_ahead(tmp_path, state, extra, flags):
    """The tracking ref outlived the merged branch, so `@{u}` resolves. The tip is the
    landed PR's head (``ahead1``: one commit past the stale ref, pushed from elsewhere).
    The script confirms the branch with ls-remote, finds it gone, and asks GitHub.

    RED on 13c01c0a1 for ``ahead0`` (K1): the probe ran only when something was ahead,
    so the local ref was deleted as "still on origin until PR merges" (FALSE: origin's
    branch is gone; for CLOSED its work then existed nowhere), and --pr opened a new PR
    for a landed branch."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely(prune=False)
    if extra:
        tip = f.commit("b.txt")
    f.prs((state, tip))
    p = f.run(*flags)
    assert p.returncode == 0, p.stderr
    assert "upstream is gone from origin" in p.stdout
    assert f.on_origin() is None, "not re-created through a stale @{u}"
    assert f.gh("list"), "GitHub was asked"
    assert not f.gh("create")
    assert "still on origin" not in p.stdout
    if state == "MERGED":
        assert not f.local_branch() and "(its PR merged)" in p.stdout
    else:
        assert f.local_branch() and "kept (its PR was closed unmerged)" in p.stdout
    if flags:
        assert f"--pr: its PR already {state.lower()}; skipping" in p.stdout
    f.ended(p)


def test_a_nested_branch_on_origin_is_not_mistaken_for_this_one(tmp_path):
    """ls-remote matches a bare pattern against a ref's TAIL, so `claude/wt` also
    matches refs/heads/x/claude/wt. The probe asks for the FULL ref; otherwise such a
    branch makes a stale @{u} read as live, and the push re-creates the merged one."""
    f = Fixture(tmp_path)
    pushed = f.commit("a.txt")
    f.push_then_delete_remotely(prune=False)
    tip = f.commit("b.txt")
    _git(f.env, f.origin, "update-ref", f"refs/heads/x/{BRANCH}", pushed)
    f.prs(("MERGED", tip))

    def ls(pattern: str) -> int:
        return subprocess.run(["git", "ls-remote", "--exit-code", "--heads", "origin", pattern],
                              cwd=f.wt, env=f.env, capture_output=True).returncode  # fmt: skip

    assert (ls(BRANCH), ls(f"refs/heads/{BRANCH}")) == (0, 2), "precondition: tail matching"
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "upstream is gone from origin" in p.stdout
    assert f.on_origin() is None
    f.ended(p)


def test_a_stale_upstream_whose_tip_reached_origin_main_is_not_pushed(tmp_path):
    """The stale @{u} is one commit behind the tip, and the tip reached origin/main (a
    rebase merge) before GitHub deleted the branch. Nothing is left to preserve: no
    push (the stale count of 1 is reset), and no gh call."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    f.commit("b.txt")
    _git(f.env, f.wt, "push", "origin", "HEAD:main")
    _git(f.env, f.origin, "branch", "-D", BRANCH)
    assert _git(f.env, f.wt, "rev-list", "--count", "@{u}..HEAD") == "1", "precondition: stale @{u}"
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "upstream is gone from origin" in p.stdout
    assert "no commits beyond origin/main" in p.stdout
    assert f.on_origin() is None and f.gh_calls() == [] and not f.local_branch()
    f.ended(p)


def test_an_unreachable_origin_refuses_rather_than_reading_gone(tmp_path):
    f = Fixture(tmp_path)
    f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    f.commit("b.txt")
    _git(f.env, f.main, "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))
    p = f.run()
    assert p.returncode == 1
    assert "cannot tell whether origin still has" in p.stderr
    assert "nowhere.git" in p.stderr, "git's own reason is shown (it names the remote)"
    assert f.wt.exists() and f.local_branch() and f.gh_calls() == []


def test_an_unreachable_origin_refuses_even_with_nothing_ahead(tmp_path):
    """RED on 13c01c0a1 (K1): with nothing ahead the probe was skipped, so the local ref
    was deleted as "still on origin" although origin was never asked."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    _git(f.env, f.main, "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))
    p = f.run()
    assert p.returncode == 1
    assert "cannot tell whether origin still has" in p.stderr
    assert f.wt.exists() and f.local_branch()


def test_control_a_live_upstream_with_commits_pushes_without_gh(tmp_path):
    """MUST SURVIVE. The remote branch exists (ls-remote exit 0): push, never ask gh."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    tip = f.commit("b.txt")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip and f.gh_calls() == []
    f.ended(p)


# ── the tracking ref is not the remote (round 3) ────────────────────────────────────


def test_a_tracking_ref_ahead_of_origin_s_tip_is_pushed_not_deleted(tmp_path):
    """Origin's branch was force-pushed back (A-B-C → A) and this clone never fetched,
    so ``@{u}`` still says C: nothing ahead. Counted against that stale ref, the local
    branch was deleted as "on origin" while B and C existed nowhere else. Counted
    against the tip origin REPORTS, two commits are ahead: pushed, a fast-forward.

    RED on 12daf0e13: no push, the local ref deleted, origin left at A."""
    f = Fixture(tmp_path)
    a = f.commit("a.txt")
    f.commit("b.txt")
    tip = f.commit("c.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    _git(f.env, f.origin, "update-ref", f"refs/heads/{BRANCH}", a)
    assert _git(f.env, f.wt, "rev-list", "--count", "@{u}..HEAD") == "0", "precondition: stale @{u}"
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "pushing 2 unpushed commit(s)" in p.stdout
    assert f.on_origin() == tip, "origin holds the work again"
    assert not f.local_branch() and f.gh_calls() == []
    f.ended(p)


def test_an_origin_re_created_elsewhere_rejects_the_push_and_nothing_is_removed(tmp_path):
    """Origin's branch was re-created at D, a sibling of B-C off A that this clone has
    never seen. The script fetches D, finds the tip is not contained in it, and pushes;
    origin rejects the non-fast-forward and errexit stops the run before the teardown:
    rc != 0, and the worktree and the local ref are kept.

    RED on 12daf0e13: the stale @{u} said nothing ahead, so the local ref was deleted
    with B and C on no remote."""
    f = Fixture(tmp_path)
    a = f.commit("a.txt")
    f.commit("b.txt")
    tip = f.commit("c.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    d = f.move_origin_to_a_commit_only_it_has(a, "d")
    p = f.run()
    assert p.returncode != 0
    assert "rejected" in p.stderr, "stopped by the push, not before it"
    assert f.wt.exists() and _git(f.env, f.main, "rev-parse", BRANCH) == tip
    assert f.on_origin() == d, "a divergent origin is never overwritten"
    assert ENDED not in p.stdout


def test_a_tip_origin_cannot_send_refuses(tmp_path):
    """Origin's tip is not in this clone, and the fetch that would bring it fails (here
    origin cannot pack objects, while listing its refs still works). Whether the local
    tip is contained cannot be told, so the script refuses, exit 1, as it does for an
    unreachable origin: nothing pushed, nothing removed.

    RED on 12daf0e13: the stale @{u} said nothing ahead, and the ref was deleted."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    e = f.move_origin_to_a_commit_only_it_has(tip, "e")
    _git(f.env, tmp_path, "config", "--global", "uploadpack.packObjectsHook", "false")
    p = f.run()
    assert p.returncode == 1
    assert "cannot fetch origin's tip" in p.stderr
    assert not f.has_commit(e), "the fetch really failed"
    assert f.wt.exists() and f.local_branch() and f.on_origin() == e


def test_a_ref_that_only_ends_like_this_branch_is_not_taken_for_it(tmp_path):
    """ls-remote matches even the FULL ref against a ref's tail, so a stale @{u} whose
    branch is gone still gets exit 0 when origin holds refs/heads/x/refs/heads/<branch>.
    Only the line naming exactly this ref counts: the branch is gone, GitHub is asked,
    and the merged branch is not re-created."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely(prune=False)
    _git(f.env, f.origin, "update-ref", f"refs/heads/x/refs/heads/{BRANCH}", tip)
    ls = subprocess.run(["git", "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{BRANCH}"],
                        cwd=f.wt, env=f.env, capture_output=True, text=True)  # fmt: skip
    assert ls.returncode == 0 and ls.stdout.split()[1] == f"refs/heads/x/refs/heads/{BRANCH}", (
        "precondition: only the lookalike matches"
    )
    f.prs(("MERGED", tip))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "upstream is gone from origin" in p.stdout
    assert f.on_origin() is None and f.gh("list")
    assert not f.local_branch() and "(its PR merged)" in p.stdout
    f.ended(p)


def test_control_origin_ahead_of_the_tip_is_fetched_and_the_ref_deleted(tmp_path):
    """MUST SURVIVE (it passes on 12daf0e13 too). Someone pushed E on top of this tip and
    this clone never fetched it: ``@{u}`` is stale BEHIND. Origin already holds every
    local commit, so nothing is pushed and the local ref is deleted. E is not in this
    clone, so the containment check needs the fetch first: without it, the check on a
    missing object errors and errexit ends the run (rc != 0)."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    e = f.move_origin_to_a_commit_only_it_has(tip, "e")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "pushing" not in p.stdout
    assert f.on_origin() == e and not f.local_branch()
    f.ended(p)


# ── origin's own main, and the real session layout (round 5) ─────────────────────────


def _seed_origin_with(f: Fixture, commit: str) -> None:
    """Give origin ``commit``'s objects without any branch naming it."""
    _git(f.env, f.wt, "push", "origin", f"{commit}:refs/tmp/seed")
    _git(f.env, f.origin, "update-ref", "-d", "refs/tmp/seed")


@pytest.mark.parametrize("layout", ["session", "no-upstream", "stale-upstream"])
def test_a_rewound_origin_main_is_not_trusted_to_hold_the_work(tmp_path, layout):
    """E1a-c. The session's commits reached origin's main by a fast-forward push (the
    local origin/main moved with them), then origin's main was rewound and this clone
    never fetched. The local origin/main holds the tip; origin holds it nowhere.
    Measured against the local ref, the branch was deleted as having "no commits
    beyond origin/main". Measured against origin's own main, the work is unpushed:
    pushed.

    RED on d4bd0387e in every layout."""
    f = Fixture(tmp_path, session=layout == "session")
    base = _git(f.env, f.origin, "rev-parse", "main")
    f.commit("a.txt")
    tip = f.commit("c.txt")
    if layout == "stale-upstream":
        _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    _git(f.env, f.wt, "push", "origin", "HEAD:main")
    if layout == "stale-upstream":
        _git(f.env, f.origin, "update-ref", "-d", f"refs/heads/{BRANCH}")
    _git(f.env, f.origin, "update-ref", "refs/heads/main", base)
    assert _git(f.env, f.wt, "rev-list", "--count", "origin/main..HEAD") == "0", (
        "precondition: the local origin/main is stale-ahead"
    )
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "pushing 2 unpushed commit(s)" in p.stdout
    assert "no commits beyond origin/main" not in p.stdout
    assert f.on_origin() == tip, "the work is on origin"
    f.ended(p)


@pytest.mark.parametrize("layout", ["session", "no-upstream"])
def test_origin_holding_the_branch_ahead_needs_no_upstream_to_end_cleanly(tmp_path, layout):
    """E2. This clone never pushed the branch (no upstream, or @{u}=origin/main), but
    origin holds it at D, a descendant of the tip pushed from elsewhere. Origin
    already holds every local commit: no push, no gh, the ref deleted.

    RED on d4bd0387e for ``no-upstream``: without a resolving upstream origin was never
    asked, so it pushed, the push was rejected, and the run failed. (``session``
    passed there: its @{u}, origin/main, resolved, so origin's branch was asked.)"""
    f = Fixture(tmp_path, session=layout == "session")
    tip = f.commit("a.txt")
    _seed_origin_with(f, tip)
    d = f.move_origin_to_a_commit_only_it_has(tip, "d")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "pushing" not in p.stdout and f.gh_calls() == []
    assert f.on_origin() == d and not f.local_branch()
    f.ended(p)


def test_an_origin_branch_diverged_with_no_upstream_to_it_refuses_at_the_push(tmp_path):
    """E3. No upstream, and origin holds the branch at X, a sibling of this tip. Its
    tip is fetched, the local commits it lacks are pushed, origin refuses the
    non-fast-forward, and the script exits 1 with its OWN refusal: the worktree and
    the ref kept, origin untouched.

    RED on d4bd0387e: no refusal line (the push's errexit alone)."""
    f = Fixture(tmp_path)
    a = f.commit("a.txt")
    tip = f.commit("c.txt")
    _seed_origin_with(f, a)
    x = f.move_origin_to_a_commit_only_it_has(a, "x")
    p = f.run()
    assert p.returncode == 1
    assert "the push to origin failed" in p.stderr
    assert f.wt.exists() and _git(f.env, f.main, "rev-parse", BRANCH) == tip
    assert f.on_origin() == x


def test_an_unreachable_origin_refuses_with_no_upstream_too(tmp_path):
    """S6d. With no upstream, origin used to go unasked until the push failed (git's
    rc 128, and no refusal of the script's own). Origin is now read first, whatever
    the upstream: exit 1 with the refusal, gh never asked, nothing removed."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    _git(f.env, f.main, "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))
    p = f.run()
    assert p.returncode == 1
    assert "cannot tell whether origin still has" in p.stderr
    assert "nowhere.git" in p.stderr, "git's own reason is shown (it names the remote)"
    assert f.wt.exists() and f.local_branch() and f.gh_calls() == []


def test_a_new_session_is_not_called_a_stale_tracking_ref(tmp_path):
    """A new session's @{u} is origin/main, which says nothing about this branch. Its
    first teardown pushes it and says the branch was not on origin, not that its
    upstream went stale.

    RED on d4bd0387e: "its upstream is gone from origin (a stale tracking ref)"."""
    f = Fixture(tmp_path, session=True)
    tip = f.commit("a.txt")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "not on origin" in p.stdout and "stale tracking ref" not in p.stdout
    assert f.on_origin() == tip and not f.local_branch()
    f.ended(p)


def test_a_ref_that_only_ends_like_main_is_not_taken_for_origin_s_main(tmp_path):
    """The exact-line rule for main too. Origin's main is at its base, and a lookalike,
    refs/heads/x/refs/heads/main, holds this tip (it sorts after refs/heads/main in
    ls-remote's output). Taken for main, the tip would read as already on origin's main
    and the branch would be deleted unpushed. Counted against the real main: pushed."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.wt, "push", "origin", "HEAD:refs/heads/x/refs/heads/main")
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "no commits beyond origin/main" not in p.stdout
    assert f.on_origin() == tip
    f.ended(p)


def test_control_an_empty_new_session_ends_cleanly(tmp_path):
    """MUST SURVIVE (passes on d4bd0387e too). The real layout with nothing committed:
    no commits beyond origin's main, nothing pushed, the ref deleted."""
    f = Fixture(tmp_path, session=True)
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "no commits beyond origin/main" in p.stdout
    assert f.on_origin() is None and not f.local_branch()
    f.ended(p)


def test_origin_s_main_ahead_of_this_clone_is_fetched_before_counting(tmp_path):
    """Origin's main moved on (M, a commit only origin has) since this clone fetched.
    The branch is not on origin, so its commits are counted against origin's main,
    whose tip is fetched first; the session's commit is still beyond it: pushed."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    m = _git(f.env, f.origin, "commit-tree", "main^{tree}", "-p", "main", "-m", "m")
    _git(f.env, f.origin, "update-ref", "refs/heads/main", m)
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.has_commit(m), "origin's main tip was fetched"
    assert "pushing 1 unpushed commit(s)" in p.stdout and f.on_origin() == tip
    f.ended(p)


def test_origin_s_main_tip_that_cannot_be_fetched_refuses(tmp_path):
    """As above, but origin cannot send objects (listing its refs still works): what
    origin's main holds cannot be told, so the script refuses, exit 1, nothing pushed,
    nothing removed."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    m = _git(f.env, f.origin, "commit-tree", "main^{tree}", "-p", "main", "-m", "m")
    _git(f.env, f.origin, "update-ref", "refs/heads/main", m)
    _git(f.env, tmp_path, "config", "--global", "uploadpack.packObjectsHook", "false")
    p = f.run()
    assert p.returncode == 1
    assert "cannot fetch origin's tip of refs/heads/main" in p.stderr
    assert not f.has_commit(m), "the fetch really failed"
    assert f.wt.exists() and f.local_branch() and f.on_origin() is None


# ── a detached HEAD, and --pr against origin's live main (round 6) ───────────────────


def _detached_with_work(f: Fixture, how: str) -> tuple[str, str]:
    """Two commits on the branch, then HEAD detached at the base (== origin's main): by a
    checkout of a commit, or by an interactive rebase paused at `break` before its first
    pick. Returns (base, the branch's tip)."""
    base = _git(f.env, f.origin, "rev-parse", "main")
    f.commit("a.txt")
    tip = f.commit("c.txt")
    if how == "checkout":
        _git(f.env, f.wt, "checkout", "-q", "--detach", base)
        assert _git(f.env, f.wt, "branch", "--show-current") == "", "precondition: detached"
    else:
        _pause_a_rebase_at_break(f, base)
    assert _git(f.env, f.wt, "rev-parse", "HEAD") == base
    return base, tip


def _pause_a_rebase_at_break(f: Fixture, onto: str) -> None:
    """A real `git rebase -i <onto>`, its todo list opened with `break`: it stops before
    its first pick, HEAD detached at ``onto``, the rebase's state in the worktree's git dir."""
    editor = f.bin / "seq-editor"
    editor.write_text('#!/bin/sh\n{ echo break; cat "$1"; } > "$1.new" && mv "$1.new" "$1"\n')
    editor.chmod(0o755)
    subprocess.run(["git", "rebase", "-i", onto], cwd=f.wt, capture_output=True,
                   env={**f.env, "GIT_SEQUENCE_EDITOR": str(editor)})  # fmt: skip
    assert "rebase in progress" in _git(f.env, f.wt, "status"), "precondition: paused"
    assert _git(f.env, f.wt, "branch", "--show-current") == "", "precondition: detached"


@pytest.mark.parametrize("how", ["checkout", "rebase-break"])
@pytest.mark.parametrize("layout", ["session", "no-upstream"])
def test_a_detached_head_refuses_and_removes_nothing(tmp_path, layout, how):
    """X3/X4. The branch holds two commits origin never had, and HEAD is detached at a
    commit origin's main already has. With no branch name, the teardown measured the
    detached HEAD ("no commits beyond origin/main"), removed the worktree (a paused
    rebase lost its state) and then failed at `git branch -D ''`. It now refuses before
    asking anyone: exit 1, nothing pushed, the worktree, the ref and the rebase kept.

    RED on a0c4de2a3 in every layout and both ways."""
    f = Fixture(tmp_path, session=layout == "session")
    _base, tip = _detached_with_work(f, how)
    p = f.run()
    assert p.returncode == 1
    assert "HEAD is detached" in p.stderr
    assert f.wt.exists() and _git(f.env, f.main, "rev-parse", BRANCH) == tip
    assert f.on_origin() is None and f.gh_calls() == []
    if how == "rebase-break":
        assert "rebase in progress" in _git(f.env, f.wt, "status"), "the paused rebase survives"


def test_a_detached_head_at_the_branch_tip_refuses_before_any_gh_call(tmp_path):
    """X1. HEAD detached at the branch's own tip (which has work beyond main). It was
    refused, but for the wrong reason: after `gh pr list --head ''` (an empty branch name)
    and a push git rejects ("not currently on a branch"). Now the refusal is the detached
    HEAD's own, and neither gh nor origin is asked.

    RED on a0c4de2a3: gh was called with an empty --head."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    tip = f.commit("c.txt")
    _git(f.env, f.wt, "checkout", "-q", "--detach", tip)
    p = f.run()
    assert p.returncode == 1
    assert "HEAD is detached" in p.stderr
    assert f.gh_calls() == [], "no gh pr list --head ''"
    assert f.wt.exists() and f.local_branch()


# ── round 7: an empty session's paused rebase; no origin query before a refusal ───────


def _record_origin_queries(f: Fixture) -> Path:
    """From here on, log every conversation with origin, through the remote's own pack
    commands: `ls-remote` and `fetch` run upload-pack, a push runs receive-pack."""
    log = f.tmp / "origin-queries.log"
    for pack in ("upload-pack", "receive-pack"):
        wrapper = f.bin / f"logged-{pack}"
        wrapper.write_text(f'#!/bin/sh\necho {pack} >> "{log}"\nexec git {pack} "$@"\n')
        wrapper.chmod(0o755)
        _git(f.env, f.main, "config", f"remote.origin.{pack.replace('-', '')}", str(wrapper))
    return log


def _queries(log: Path) -> list[str]:
    return log.read_text().split() if log.exists() else []


def test_control_the_origin_recorder_hears_a_normal_teardown(tmp_path):
    """MUST SURVIVE. The recorder is not vacuous: the one `ls-remote`, then the push."""
    f = Fixture(tmp_path, session=True)
    tip = f.commit("a.txt")
    log = _record_origin_queries(f)
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert _queries(log) == ["upload-pack", "receive-pack"]
    assert f.on_origin() == tip
    f.ended(p)


@pytest.mark.parametrize("how", ["checkout", "rebase-break"])
def test_a_detached_head_asks_origin_nothing(tmp_path, how):
    """r6 panel LOW: the detached refusal comes before the `ls-remote`, pinned by what
    origin actually hears (a guard moved below the query would still refuse, with the
    same message)."""
    f = Fixture(tmp_path, session=True)
    _detached_with_work(f, how)
    log = _record_origin_queries(f)
    p = f.run()
    assert p.returncode == 1 and "HEAD is detached" in p.stderr
    assert _queries(log) == [] and f.gh_calls() == []


@pytest.mark.parametrize("layout", ["session", "no-upstream"])
def test_an_otherwise_empty_session_paused_in_a_rebase_is_kept(tmp_path, layout):
    """r6 panel (Grok, GLM): does the empty-session path ("no commits beyond origin/main":
    the ref deleted, the worktree removed) run before the detached guard, which sits in the
    `else` arm? No: the only removal is after the guard, so a real `rebase -i` paused at
    `break` in a session with nothing beyond origin's main refuses, and the worktree, the
    rebase and the ref are kept. A PIN (it passes on 99503ab3e); the sweep's
    guard-removed mutant is what makes it one."""
    f = Fixture(tmp_path, session=layout == "session")
    base = _git(f.env, f.origin, "rev-parse", "main")
    _pause_a_rebase_at_break(f, base)
    log = _record_origin_queries(f)
    p = f.run()
    assert p.returncode == 1 and "HEAD is detached" in p.stderr
    assert f.wt.exists() and "rebase in progress" in _git(f.env, f.wt, "status")
    assert _git(f.env, f.main, "rev-parse", BRANCH) == base
    assert _queries(log) == [] and f.gh_calls() == []


def test_an_unborn_branch_refuses_with_its_own_reason_before_asking_origin(tmp_path):
    """r6 panel LOW. A branch with no commit yet (`git switch --orphan`) is NOT detached:
    `git branch --show-current` names it. On 99503ab3e the script asked origin, then died
    on `git rev-list <main>..HEAD` with git's "ambiguous argument" (rc 128). It now
    refuses, exit 1, with its own reason, before asking origin; nothing is removed.

    RED on 99503ab3e."""
    f = Fixture(tmp_path, session=True)
    _git(f.env, f.wt, "switch", "-q", "--orphan", "unborn")
    assert _git(f.env, f.wt, "branch", "--show-current") == "unborn", "precondition"
    log = _record_origin_queries(f)
    p = f.run()
    assert p.returncode == 1, (p.returncode, p.stderr)
    assert "'unborn' has no commits yet" in p.stderr and "detached" not in p.stderr
    assert _queries(log) == [] and f.gh_calls() == []
    assert f.wt.exists() and f.local_branch()


@pytest.mark.parametrize("layout", ["session", "no-upstream"])
def test_pr_flag_counts_against_origin_s_live_main(tmp_path, layout):
    """P1. E1a with --pr: the session's commits reached origin's main and it was rewound,
    so the LOCAL origin/main still holds the tip. The push arm (round 5) pushes; --pr read
    the local ref, found "no commits ahead of origin/main" and skipped the PR. Counted
    against origin's live main, the two commits are ahead: the PR is opened with both.

    RED on a0c4de2a3 in both layouts."""
    f = Fixture(tmp_path, session=layout == "session")
    base = _git(f.env, f.origin, "rev-parse", "main")
    f.commit("a.txt")
    tip = f.commit("c.txt")
    _git(f.env, f.wt, "push", "origin", "HEAD:main")
    _git(f.env, f.origin, "update-ref", "refs/heads/main", base)
    p = f.run("--pr")
    assert p.returncode == 0, p.stderr
    assert "no commits ahead" not in p.stdout
    assert f.on_origin() == tip
    assert f.gh("create") == [
        ["pr", "create", "--draft", "--base", "main", "--title", TAG, "--body", "- c.txt\n- a.txt"]
    ]
    f.ended(p)


def test_pr_flag_fetches_origin_s_main_when_the_clone_lacks_it(tmp_path):
    """--pr on a branch already on origin (so the push arm never needed main), while origin's
    main moved to M, a commit only origin has. --pr fetches M before counting against it:
    the PR is opened, where counting against a missing object would end the run."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    m = _git(f.env, f.origin, "commit-tree", "main^{tree}", "-p", "main", "-m", "m")
    _git(f.env, f.origin, "update-ref", "refs/heads/main", m)
    p = f.run("--pr")
    assert p.returncode == 0, p.stderr
    assert f.has_commit(m), "origin's main tip was fetched"
    assert f.on_origin() == tip
    assert f.gh("create") == [
        ["pr", "create", "--draft", "--base", "main", "--title", TAG, "--body", "- a.txt"]
    ]
    f.ended(p)


# ── --pr on a live branch ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_pr_flag_on_a_live_branch_whose_pr_landed_at_the_tip_creates_nothing(tmp_path, state):
    """RED on 13c01c0a1. The remote branch still exists (a PR closed unmerged keeps it;
    so does a merge with delete_branch_on_merge off), so the push path never asked
    GitHub, and --pr opened a NEW PR for work that already landed. The answer steers
    only --pr: the branch is on origin, so its local ref goes as it would without --pr."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    f.prs((state, tip))
    p = f.run("--pr")
    assert p.returncode == 0, p.stderr
    assert not f.gh("create")
    assert f"--pr: its PR already {state.lower()}; skipping" in p.stdout
    assert f.on_origin() == tip and not f.local_branch()
    assert "still on origin until PR merges" in p.stdout
    f.ended(p)


def test_control_pr_flag_on_a_live_branch_with_work_past_a_closed_pr_creates(tmp_path):
    """MUST SURVIVE. The PR was closed at an OLDER commit: the new work is pushed and
    gets its own PR (a CLOSED row decides only for a tip it contains)."""
    f = Fixture(tmp_path)
    closed = f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    tip = f.commit("b.txt")
    f.prs(("CLOSED", closed))
    p = f.run("--pr")
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip
    assert f.gh("create") == [
        ["pr", "create", "--draft", "--base", "main", "--title", TAG, "--body", "- b.txt\n- a.txt"]
    ]
    f.ended(p)


def test_pr_flag_on_a_live_branch_when_gh_cannot_answer_skips_with_a_warning(tmp_path):
    """gh fails: whether the PR landed is unknown, so no PR is opened. The branch itself
    is on origin, so the teardown still completes (rc 0)."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    f.gh_fails("HTTP 502: Bad Gateway")
    p = f.run("--pr")
    assert p.returncode == 0, p.stderr
    assert "cannot tell whether this branch's PR already landed" in p.stderr
    assert "Bad Gateway" in p.stderr
    assert f.gh("list") and not f.gh("create")
    assert f.on_origin() == tip
    f.ended(p)


# ── origin/main, never the local main ──────────────────────────────────────────────


@pytest.mark.parametrize("flags", [(), ("--pr",)], ids=["plain", "pr"])
def test_work_only_in_the_local_main_is_still_pushed(tmp_path, flags):
    """The script compares with origin/main, never the local main (the primary checkout
    is never pulled, and may hold anything). Here the local main was fast-forwarded to
    the session's tip but never pushed: the work is on no remote, so it is pushed, and
    --pr opens its PR with the commit in its body."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.main, "merge", "--ff-only", BRANCH)
    assert _git(f.env, f.main, "rev-parse", "main") == tip
    assert _git(f.env, f.main, "rev-parse", "origin/main") != tip
    p = f.run(*flags)
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip
    if flags:
        assert f.gh("create") == [
            ["pr", "create", "--draft", "--base", "main", "--title", TAG, "--body", "- a.txt"]
        ]
    f.ended(p)


@pytest.mark.parametrize("flags", [(), ("--pr",)], ids=["plain", "pr"])
def test_work_already_on_origin_main_needs_no_push_while_the_local_main_is_behind(tmp_path, flags):
    """The session's tip reached origin/main (a rebase merge) and the local main never
    pulled it: nothing to preserve, so no push and no gh call, even for --pr (the
    commits-ahead check runs BEFORE --pr asks GitHub)."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.wt, "push", "origin", "HEAD:main")
    assert _git(f.env, f.main, "rev-parse", "origin/main") == tip
    assert _git(f.env, f.main, "rev-parse", "main") != tip
    p = f.run(*flags)
    assert p.returncode == 0, p.stderr
    assert "no commits beyond origin/main" in p.stdout
    assert f.on_origin() is None and f.gh_calls() == [] and not f.local_branch()
    if flags:
        assert "--pr: no commits ahead of origin/main; skipping PR" in p.stdout
    f.ended(p)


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
    f.ended(p)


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
    f.ended(p)


def test_control_commits_after_the_closed_head_are_pushed(tmp_path):
    """MUST SURVIVE. The PR was closed at an OLDER commit, the remote branch is gone:
    the work after it belongs to no PR, so it is pushed (not lost with the local ref)."""
    f = Fixture(tmp_path)
    closed = f.commit("a.txt")
    f.push_then_delete_remotely()
    tip = f.commit("b.txt")
    f.prs(("CLOSED", closed))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip and not f.local_branch()
    f.ended(p)


def test_control_an_open_pr_with_its_branch_gone_is_pushed(tmp_path):
    """MUST SURVIVE. An OPEN PR whose remote branch is gone: pushing restores it."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    f.push_then_delete_remotely()
    f.prs(("OPEN", tip))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip
    f.ended(p)


def test_control_an_up_to_date_upstream_never_asks_github(tmp_path):
    """MUST SURVIVE. With a live upstream and nothing ahead, the script asks gh nothing.
    (Since round 2 it does ask ORIGIN, through the ls-remote probe; on c3b78b81a it asked
    no one at all.)"""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    _git(f.env, f.wt, "push", "-u", "origin", BRANCH)
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip and not f.local_branch()
    assert f.gh_calls() == []
    f.ended(p)


def test_control_pr_flag_on_unlanded_work_still_creates(tmp_path):
    """MUST SURVIVE. --pr on a never-pushed branch with work: pushed, then the PR opened
    with the tag as its title and the commits as its body, as a draft."""
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    p = f.run("--pr")
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip
    assert f.gh("create") == [
        ["pr", "create", "--draft", "--base", "main", "--title", TAG, "--body", "- a.txt"]
    ]
    f.ended(p)


def test_pr_flag_reuses_the_push_paths_answer(tmp_path):
    """With no upstream the push path already asked GitHub; --pr does not ask again."""
    f = Fixture(tmp_path)
    f.commit("a.txt")
    p = f.run("--pr")
    assert p.returncode == 0, p.stderr
    assert len(f.gh("list")) == 1 and len(f.gh("create")) == 1


def test_an_empty_session_without_gh_ends_cleanly(tmp_path):
    """No commits beyond origin/main: no work to preserve, so neither gh nor a push is
    needed (RED on c3b78b81a: the whole-history count asked gh, and refused). The
    session is still deregistered."""
    f = Fixture(tmp_path, gh=False)
    f.without_gh()
    reg = tmp_path / "home" / ".claude" / "plans" / "active-sessions.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"sessions": [{"id": TAG}]}))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert "no commits beyond origin/main" in p.stdout
    assert f.on_origin() is None and not f.local_branch()
    assert json.loads(reg.read_text()) == {"sessions": []}
    f.ended(p)


def test_the_session_is_deregistered_and_its_marker_does_not_block_removal(tmp_path):
    f = Fixture(tmp_path)
    tip = f.commit("a.txt")
    (f.wt / ".claude-session.json").write_text("{}")
    reg = tmp_path / "home" / ".claude" / "plans" / "active-sessions.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"sessions": [{"id": TAG}, {"id": "other"}]}))
    p = f.run()
    assert p.returncode == 0, p.stderr
    assert f.on_origin() == tip
    assert json.loads(reg.read_text()) == {"sessions": [{"id": "other"}]}
    f.ended(p)
