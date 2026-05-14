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
  (branch claude/dashboard-2026-05-14 preserved — delete with: git branch -D ...)
  ✓ deregistered from ~/.claude/plans/active-sessions.json
═══ session 'dashboard' ended ═══
```

The branch is **not** deleted — it stays on `origin` for PR review or
later reopening. To fully remove: `git branch -D claude/dashboard-...` +
`git push origin --delete claude/dashboard-...`.

### Check who's running

```bash
$ jq '.sessions' ~/.claude/plans/active-sessions.json
[
  {"id": "dashboard", "worktree": "/Users/dro/rice/sibyl-dashboard", ...},
  {"id": "audit",     "worktree": "/Users/dro/rice/sibyl-audit",     ...}
]
```

Plus `git worktree list` for the git-native view.

## How the guard works

The pre-commit hook (`scripts/_session-guard.sh`, installed as
`.git/worktrees/<tag>/hooks/pre-commit` for each worktree) does three
checks in order. If any check fails, the commit aborts with a verbose
error that names the session, the expected state, and the recovery.

| Check | Catches |
|---|---|
| 1. branch == `.claude-session.json`:branch | "I accidentally `git checkout`ed to a different branch in the middle of my session." |
| 2. `pwd` == `.claude-session.json`:worktree | "Some script `cd`'d me out of the session's worktree." |
| 3. No other session in `active-sessions.json` claims this branch | Today's exact 2026-05-14 bug — two sessions, same branch. |

Pure file-mtime metadata: the guard does no network I/O, takes <50ms,
and works without any Claude Code-specific tooling.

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

## See also

- `CLAUDE.md` → "Parallel Claude Code Sessions" section for the
  quick-reference command table.
- `CLAUDE.md` → "Subagent Patterns" section for the *subagent* worktree
  pattern (different shape; both are useful).
- `~/.claude/plans/active-sessions.json` — the global registry.
- `~/.claude/plans/agent-progress.log` — subagent commit log (existing,
  unrelated to this).
