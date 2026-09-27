# Parallel Claude Code Sessions

## Why this exists

On 2026-05-14, two Claude Code sessions were running concurrently on
`/Users/dro/rice/sibyl`:

- **Session A**: working on PM-13/14 paper-trader unit guards, on branch
  `claude/2026-05-14-pm13-zombie-check-timer`, with 15 systemd unit files
  staged via `git add`.
- **Session B**: working on the `.last_check` sidecar extension to sparse
  ingest sources, on its own branch `claude/extend-sidecar-to-sparse-sources`.

Session B ran `git commit -m "<sidecar message>"`. The commit landed on
Session A's branch, with Session A's 15 staged files, and Session B's
message attached. Recovery required:

1. `git commit --amend -m "<correct PM-14 message>"` to fix Session A's
   commit.
2. `git checkout claude/extend-sidecar-to-sparse-sources` to switch back
   to Session B's branch.
3. `git add` + `git commit` again with the actual sidecar changes.

The root cause is mechanical: all top-level Claude Code sessions on this
machine share one git checkout, which means one `HEAD`, one staging
index, one working tree. Any session's `git checkout`, `git add`, or
`git commit` is visible to every other session simultaneously.

## The fix: one worktree per session

`git worktree` is git's native solution for this. It creates an isolated
checkout (separate working tree, separate `HEAD`, separate staging) backed
by the same `.git` repository. Each Claude Code session opens its own
worktree directory; branch state is independent.

Plus a session-state guard: each worktree gets a `.claude-session.json`
metadata file (gitignored, per-worktree). A pre-commit hook reads this
file and refuses commits whose branch or cwd doesn't match the recorded
owner — that catches today's bug class before the commit lands.

## Daily workflow

### Start a new session

```bash
$ scripts/new-claude-session.sh dashboard
═══ new claude session: dashboard ═══
  worktree: /Users/dro/rice/sibyl-dashboard
  branch:   claude/dashboard-2026-05-14 (off main)

  ✓ worktree created
  ✓ .claude-session.json written
  ✓ session-guard installed
  ✓ registered in ~/.claude/plans/active-sessions.json

  next steps:
    cd /Users/dro/rice/sibyl-dashboard
    # (optional) uv sync   — if you need a dev env
    claude

  when done:
    scripts/end-claude-session.sh dashboard
```

If the checkout you run the helper from has a `.claude/settings.local.json` —
the gitignored per-machine settings file, where `docs/CI_GATES.md` says to set
`SIBYL_PANEL_AUTHORS` — it is **copied** into the new worktree (a copy, never a
symlink, and never over an existing file), because `git worktree add` cannot
materialise a gitignored path and a session that starts without it is refused at
`gh pr merge`; the copy is skipped with a warning when the worktree's own
`.gitignore` does not ignore that path, since a `git add -A` there would commit
your `env` block.

### Optional second arg: fork from a different base

```bash
$ scripts/new-claude-session.sh hotfix origin/main      # latest origin/main
$ scripts/new-claude-session.sh exp main                # explicit main
$ scripts/new-claude-session.sh review claude/some-pr   # off another claude branch
```

### End a session

```bash
$ scripts/end-claude-session.sh dashboard
  pushing 3 unpushed commit(s) to origin/claude/dashboard-2026-05-14...
  ✓ worktree removed: /Users/dro/rice/sibyl-dashboard
  ✓ local branch 'claude/dashboard-2026-05-14' deleted (still on origin until PR merges)
  ✓ deregistered from ~/.claude/plans/active-sessions.json
═══ session 'dashboard' ended ═══
```

The remote branch stays on `origin` for PR review; the local ref is deleted
(`--keep-branch` keeps it). What `origin` holds is read from `origin` itself, once:
one `git ls-remote` of the full `refs/heads/<branch>` and `refs/heads/main`, never
a local tracking ref. Those can be stale in either direction: `fetch.prune` is
unset, so a ref outlives a squash-merged branch; a force-push back, a branch
re-created elsewhere, or a rewound main leaves one AHEAD of `origin`. And a new
session's `@{u}` is `origin/main`, which says nothing about the branch. A tip this
clone lacks is fetched first, and the script refuses if it cannot be. A branch on
`origin` is pushed if it has commits `origin`'s lacks; a refused push (a diverged
branch) exits 1 before the teardown. A branch not on `origin` that has commits
beyond `origin`'s main is then checked with `gh` (#2347):
- **its PR merged or closed at or after the tip:** nothing is pushed, because a squash merge deletes the remote branch
  and a push would re-create it. A merged branch's local ref is deleted; a closed one's is kept (its work is nowhere
  else).
- **`origin` or gh cannot be asked:** the script refuses with exit 1 and changes nothing.
- **no commits beyond `origin/main`:** neither gh nor a push is needed.

A detached HEAD (a paused `rebase -i`, a `git checkout <sha>`) names no branch, so the
script refuses with exit 1 before asking `origin` or gh, and removes nothing: finish or
abort the rebase (or `git switch` back to the branch), then re-run. An unborn branch
(`git switch --orphan`, no commit yet) refuses the same way, with its own reason.

`--pr` asks gh as well, even for a live branch, and always opens the PR against
`main` (`--base main`). It skips when the PR already merged or closed at or after the
tip, or when gh cannot say.

### Check who's running

```bash
$ jq '.sessions' ~/.claude/plans/active-sessions.json
[
  {"id": "dashboard", "worktree": "/Users/dro/rice/sibyl-dashboard", ...},
  {"id": "audit",     "worktree": "/Users/dro/rice/sibyl-audit",     ...}
]
```

Plus `git worktree list` for the git-native view.

## How the guards work

Defense is layered — checks fire at SessionStart, before each risky `git`
tool call, at pre-commit, and at pre-push. Every layer surfaces the same
verbose abort format (session id, expected state, recovery snippet).

### Layer 1 — SessionStart (`scripts/session_start_assert.sh`)

Wired into `.claude/settings.json` SessionStart. Prints a one-screen
"you are here" banner (session id, worktree, branch, peers). Hard-aborts
with exit 2 when the terminal is sitting on the **main checkout** with a
`claude/*` branch checked out — that combination is the 2026-05-14
bug-class precursor. Soft-warns when a worktree has lost its
`.claude-session.json` (stale from a crashed session — run
`just session-gc --apply`).

### Layer 2 — PreToolUse(Bash) (`scripts/_claude_git_pretool.sh`)

Wired into `.claude/settings.json` PreToolUse with matcher `Bash`. Reads
the bash invocation from stdin (PreToolUse JSON), regex-matches against
`git <checkout|switch|add|reset|commit>`, and blocks (exit 2) when:

- main checkout + `claude/*` branch + a staging/commit verb
- session-owned worktree + `git checkout/switch` to a non-owned branch
  (allows path-restore forms like `git checkout -- file` and re-checkout
  of the owned branch itself)

Stops the wrong commit *before* git stages anything.

### Layer 3 — pre-commit (`scripts/_session-guard.sh`)

Installed as `.git/worktrees/<tag>/hooks/pre-commit` on each worktree
and (after first-time setup, see below) on the main repo's
`.git/hooks/pre-commit`. Check ladder:

| Check | Catches |
|---|---|
| 0. Main checkout AND branch is `claude/*` | Wrong checkout — main shouldn't commit to `claude/*` at all. |
| 1. branch == `.claude-session.json`:branch | "I accidentally `git checkout`ed to a different branch in the middle of my session." |
| 2. `pwd` == `.claude-session.json`:worktree | "Some script `cd`'d me out of the session's worktree." |
| 3. No other session in `active-sessions.json` claims this branch | The exact 2026-05-14 bug — two sessions, same branch. |

Check 0 runs **unconditionally** (even when no `.claude-session.json`
exists), so the main checkout is no longer a guard blind spot.

### Layer 4 — pre-push (`just pre-push`)

The first step of the pre-push recipe re-runs `_session-guard.sh`
against the current cwd, catching any cross-session drift between the
last commit and the push.

Pure file-metadata throughout: no network I/O, sub-50ms per layer, no
Claude Code-specific tooling required.

### First-time setup on the main checkout

`new-claude-session.sh` instruments every worktree it creates, but the
main checkout's `.git/hooks/pre-commit` is empty by default. Run once
per machine:

```bash
scripts/install-session-hook.sh /Users/dro/rice/sibyl    # main checkout
```

After this the Layer 3 check 0 fires on the main checkout too. Re-run
the same command after the guard script changes.

### Bypass

When you genuinely need to commit outside the guard's view (rebase
recovery, etc.):

```bash
git commit --no-verify          # one-time bypass
SIBYL_SESSION_GUARD_DISABLE=1   # session-wide bypass
```

Don't make `--no-verify` a habit. The guard is cheap and the bug it
prevents is expensive.

## Recovery from today's bug class (if it happens again)

You ran `git commit` and the result feels wrong (wrong message, wrong
files, or both). Don't push. Run:

```bash
$ git log -1 --stat                 # see what actually got committed
$ git branch --show-current         # confirm which branch the commit is on
$ git diff HEAD^ HEAD               # see the diff vs the previous commit
```

Then decide:

| Symptom | Recovery |
|---|---|
| Right files, wrong message | `git commit --amend -m "<correct msg>"` |
| Wrong files, right branch | `git reset --soft HEAD~1` → restage what you wanted → recommit |
| Right files, wrong branch | `git reset --soft HEAD~1` → stash → `git checkout <correct branch>` → unstash → recommit |
| Both wrong | Combine: amend message → reset soft → restage correctly → recommit |

If you've already pushed: `git revert <bad-sha>` is safer than
`git push --force`, especially on shared branches.

## Disk / setup notes

Each worktree needs its own `.venv` if you want to run code. Two
options:

- **Per-worktree `.venv` (recommended)**: `cd ../sibyl-<tag> && uv sync`.
  Clean, isolated, ~1-3GB per worktree. uv's content-addressed cache
  makes subsequent syncs fast (mostly metadata).
- **Shared `.venv` via symlink**: `ln -s ../sibyl/.venv ../sibyl-<tag>/.venv`.
  Fast, no extra disk, but Python's `sys.executable` may report the
  original path — most tooling handles this fine, occasionally a tool
  gets confused.

`new-claude-session.sh` doesn't run `uv sync` automatically. Some
sessions don't need a dev env (e.g., audit sessions doing `gh pr view`
and reading code). Run `uv sync` yourself when needed.

## What's still in the main checkout

`/Users/dro/rice/sibyl` (the original clone) remains on `main` and is
fine for one-off PR reviews, `git log` browsing, or running scripts that
don't mutate state. The guard ignores worktrees without
`.claude-session.json`, so commits from `main` aren't blocked (though
you should rarely commit directly to `main` regardless).

If you're going to do real work, start a session first:

```bash
# Bad: edit + commit on main (no isolation, no session metadata)
$ cd /Users/dro/rice/sibyl && vim foo.py && git commit -am "..."

# Good: spin up a session, work in the worktree
$ scripts/new-claude-session.sh featurename
$ cd /Users/dro/rice/sibyl-featurename
$ vim foo.py && git commit -am "..."
```

## Commit signing in `claude/*` worktrees

`scripts/new-claude-session.sh` now sets `commit.gpgsign=false` *per worktree*
(via `git config --worktree`, gated by `extensions.worktreeConfig=true` on the
main repo). Rationale: the user's signing key is on a Yubikey that requires a
physical touch per signature — uncacheable. When Claude commits unattended,
the touch never arrives and the commit hangs in `pinentry-mac`.

What this means:

- Commits made *inside* a `claude/<tag>` worktree are unsigned (visible in
  GitHub's "Verified" column on each commit).
- Commits made in the main checkout (`/Users/dro/rice/sibyl`) **still sign**
  normally — the user's global `commit.gpgsign=true` is unchanged.
- Re-sign happens at merge time: GitHub squash-merge signs with its own
  verified key, or run `git rebase --signoff origin/main` locally before
  fast-forwarding.

To verify a fresh worktree picked up the config:

```bash
git -C ../sibyl-<tag> config --worktree commit.gpgsign   # expect: false
```

## Pre-push gate (`just pre-push`)

`justfile` ships a `pre-push` recipe that mirrors the gates CI runs. It
composes the existing `check` recipe (`ruff check` + `ruff format --check`)
with new helpers scoped to the branch's diff vs `origin/main`:

| Step | Script | Scope |
|---|---|---|
| ruff lint + format check | `just check` | full tree (same as CI) |
| mypy | `scripts/mypy_changed.sh` | `src/sibyl/**/*.py` changed vs `origin/main` |
| pytest | `scripts/pytest_changed.sh` | `tests/unit/<pkg>/` for each changed package |
| config validate | `uv run sibyl config validate --strict` | always |
| OpenAPI drift | `scripts/check_portal_api_drift.py --strict-added` | always |

`mypy_changed.sh` and `pytest_changed.sh` exit 0 with a notice when no
relevant files changed, so the recipe stays fast (~5–60s on a small diff).
Set `BASE_REF=origin/main` (default) to control the diff base.

Run it before every `git push` — typical loop ~2 minutes, vs. ~25 minutes
waiting for CI to tell you the same thing.

## Stale-session GC (`just session-gc`)

When a worktree dies outside `end-claude-session.sh` (terminal crash, manual
`rm -rf`, reboot), its entry lingers in `~/.claude/plans/active-sessions.json`
and the dual-claim check then falsely fires on the next session reusing that
tag.

```bash
just session-gc                                # dry-run; list stale entries
just session-gc --apply                        # remove from registry
just session-gc --apply --prune-stale-branches # also drop local branches
```

`--prune-stale-branches` only deletes *local* branches; the `origin/claude/...`
copies stay (they're the only durable record of the work).

## Branch lifecycle

The intended steady state is **N worktrees = N concurrent sessions = N branches**.
Everything else is dead weight. The scripts now enforce that:

| State | Local worktree | Local branch | Remote branch |
|---|---|---|---|
| Actively coding | exists | exists | exists |
| `end-claude-session.sh <tag>` done | removed | **removed** (was preserved before 2026-05-17) | exists, pending PR |
| PR merged on GitHub | — | — | **auto-removed** (`delete_branch_on_merge` enabled) |

`end-claude-session.sh` deletes the local branch by default after a successful
push — the work is on origin, the local ref is dead weight — and when the branch's
PR merged (nothing is pushed, #2347) or it has no commits beyond `origin/main`. A
branch whose PR was closed unmerged is kept. Pass `--keep-branch` if you need to
reopen the same session later without re-cloning.

The remote branch stays alive only as long as its PR is open. The Sibyl repo
has GitHub's "Automatically delete head branches" enabled (verify with
`gh api repos/sibyl-o/sibyl --jq .delete_branch_on_merge` → `true`), so merging
a PR auto-removes the `origin/claude/...` ref.

To sweep stale *local* mirrors of `origin/*` refs that GitHub has already
removed, run `just dev-status` (which now invokes `git fetch --prune origin`)
or `git fetch --prune origin` directly.

## Recommended shell-prompt indicator

Half the bug-class is "two terminals look identical, human picks the
wrong one." The guards above catch the *commit*; a visible prompt
catches the *human*. Add to `~/.bashrc` or `~/.zshrc`:

```bash
# Show "[claude:<tag>]" in the prompt when sitting in a Claude session worktree.
_claude_session_tag() {
    local f="$(git rev-parse --show-toplevel 2>/dev/null)/.claude-session.json"
    [[ -f "$f" ]] || return
    command -v jq >/dev/null && printf '[claude:%s] ' "$(jq -r '.id' "$f")"
}
# bash: PROMPT_COMMAND='PS1="$(_claude_session_tag)$ORIG_PS1"'
# zsh:  setopt PROMPT_SUBST; PROMPT='$(_claude_session_tag)'$PROMPT
```

Out-of-repo by design — shell configuration is personal and varies.

## See also

- `CLAUDE.md` → "Parallel Claude Code Sessions" section for the
  quick-reference command table.
- `CLAUDE.md` → "Subagent Patterns" section for the *subagent* worktree
  pattern (different shape; both are useful).
- `~/.claude/plans/active-sessions.json` — the global registry.
- `~/.claude/plans/agent-progress.log` — subagent commit log (existing,
  unrelated to this).
