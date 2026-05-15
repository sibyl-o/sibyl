# Plan — Parallel Claude Code sessions on Sibyl: worktrees + session-state guard

## Context

Today's session (2026-05-14) directly demonstrated the failure mode this plan addresses. Two Claude Code sessions were operating on `/Users/dro/rice/sibyl/` simultaneously — one working on PM-13/14 paper-trader unit guards (`claude/2026-05-14-pm13-zombie-check-timer` branch), the other on the sidecar-pattern extension (`claude/extend-sidecar-to-sparse-sources`).

A `git commit` from the sidecar session landed on the *other* session's branch with 15 staged files that the sidecar session never touched. Recovery required `git commit --amend` to fix the message + branch switching to commit the actual sidecar work. The bug class: **all Claude Code sessions on this machine share one git checkout, one HEAD, one staging area** — any session's branch switch or `git add` is visible to every other session.

The user already uses `claude/<topic>` branch naming and has subagent worktree infrastructure for cross-domain changes (`CLAUDE.md` line 287), but that's for *one* Claude Code session spawning subagents — not multiple top-level sessions running in parallel terminals.

## Goal

Make it impossible (or at minimum: loud and obvious) for two parallel Claude Code sessions to interfere with each other's git state. User-selected approach:
1. **One git worktree per parallel task** (full isolation)
2. **Session state file** in `~/.claude/plans/active-sessions.json` (active-collision prevention)

## Recommended workflow

For every concurrent Claude Code session, run `scripts/new-claude-session.sh <tag>` first. That creates an isolated worktree at `../sibyl-<tag>` on branch `claude/<tag>-<date>`, registers the session globally, and installs a git pre-commit hook that refuses commits whose branch doesn't match the session's owner. The user `cd`s into the new dir and opens Claude Code there.

When done: `scripts/end-claude-session.sh <tag>` removes the worktree + deregisters.

## Critical files to create / modify

| Path | Purpose |
|---|---|
| `scripts/new-claude-session.sh` | Bootstrap: `git worktree add ../sibyl-<tag>` + branch `claude/<tag>-YYYY-MM-DD` + writes `.claude-session.json` at worktree root + appends to `~/.claude/plans/active-sessions.json` + installs `.git/hooks/pre-commit` symlink to `scripts/_session-guard.sh` |
| `scripts/end-claude-session.sh` | Teardown: `git worktree remove` (auto-commits dirty changes first per existing `claude-worktree-guard` pattern, `CLAUDE.md` line 295) + removes entry from `active-sessions.json` |
| `scripts/_session-guard.sh` | Pre-commit hook body: reads `.claude-session.json` + `active-sessions.json`, verifies (a) current branch == session's branch, (b) `pwd` == session's worktree path, (c) no OTHER session in registry owns this branch. Aborts with explicit error on mismatch. |
| `scripts/install-session-hook.sh` | Idempotent: installs the pre-commit symlink into an existing worktree. Called by `new-claude-session.sh` + can be re-run on existing worktrees to upgrade them. |
| `.gitignore` (modify) | Add `.claude-session.json` (per-worktree metadata, never committed) |
| `CLAUDE.md` (modify) | New "## Parallel Claude Code Sessions" section after the existing "Subagent Patterns" section (line 282). One-paragraph quickstart + table of commands. |
| `docs/parallel-sessions.md` | Full guide: rationale, recovery patterns (what to do when commit lands on wrong branch — exactly today's incident), how to migrate existing solo workflow to worktrees, .venv sharing notes. |

## File schemas

### `.claude-session.json` (per-worktree, gitignored)

```json
{
  "id": "dashboard",
  "worktree": "/Users/dro/rice/sibyl-dashboard",
  "branch": "claude/dashboard-2026-05-14",
  "created_at": "2026-05-14T22:30:00-04:00",
  "pid": 0
}
```

`pid` is informational only (not enforced — Claude Code's pid isn't reliably visible to bash hooks).

### `~/.claude/plans/active-sessions.json` (global registry)

```json
{
  "sessions": [
    {"id": "dashboard", "worktree": "...", "branch": "claude/dashboard-2026-05-14", "created_at": "..."},
    {"id": "audit",     "worktree": "...", "branch": "claude/audit-2026-05-14",     "created_at": "..."}
  ]
}
```

## Pre-commit guard logic (in `scripts/_session-guard.sh`)

```
1. If $(git rev-parse --show-toplevel)/.claude-session.json doesn't exist:
   → exit 0 (legacy / non-session checkouts unaffected)

2. Read worktree, branch from .claude-session.json

3. If `git branch --show-current` ≠ session.branch:
   → ABORT: "Commit blocked. Session '$id' owns branch '$branch' but
            you're on '$current'. Either switch back or call
            new-claude-session.sh for the new task."

4. If `pwd` real path ≠ session.worktree:
   → ABORT: similar message about cwd mismatch

5. For each entry in ~/.claude/plans/active-sessions.json:
   if entry.branch == session.branch AND entry.id ≠ session.id:
   → ABORT: "Branch '$branch' is also claimed by session '$other_id'
            at $other_worktree. Two sessions on one branch =
            today's bug. Pick a different branch."

6. exit 0 (commit proceeds)
```

Bypass exists: `git commit --no-verify` — intentional, for emergencies. The guard is a tripwire, not a lock.

## Existing patterns to reuse

- **Subagent worktree pattern** (`CLAUDE.md:286-299`): the architecture already understands worktrees; this plan extends the same model to top-level sessions.
- **`claude-worktree-guard` hook** (`CLAUDE.md:295`): auto-commits dirty worktrees on removal — `end-claude-session.sh` should respect this convention.
- **`claude-subagent-checkpoint` log** (`~/.claude/plans/agent-progress.log`, `CLAUDE.md:296`): the new sessions registry is a sibling concept — same dir, similar shape. Use the same dir to keep state co-located.
- **`hookify.sync-before-commit.local.md`** (`/Users/dro/rice/sibyl/.claude/`): existing infra for pre-commit hooks already lives in the repo — install pattern is known to the user.
- **Naming convention**: `claude/<topic>-<date>` is already established (e.g. `claude/postmortem-2026-05-13-multi-domain-outage`). New script keeps this.

## Verification

End-to-end test sequence after implementation:

1. **Bootstrap two sessions side-by-side**
   ```
   $ scripts/new-claude-session.sh dashboard
   $ scripts/new-claude-session.sh audit
   ```
   Expect: `~/rice/sibyl-dashboard` and `~/rice/sibyl-audit` exist as worktrees on distinct branches. `~/.claude/plans/active-sessions.json` lists both.

2. **Confirm pre-commit hook fires in the right dir**
   ```
   $ cd ~/rice/sibyl-dashboard
   $ touch test_file && git add test_file && git commit -m "test"
   ```
   Expect: commit succeeds (session matches).

3. **Try the failure mode that broke today**
   ```
   $ cd ~/rice/sibyl-dashboard
   $ git checkout claude/audit-2026-05-14   # try to switch to the OTHER session's branch
   $ git add . && git commit -m "wrong branch"
   ```
   Expect: hook aborts with "session 'dashboard' owns branch '...' but you're on 'claude/audit-...'" message.

4. **Try simultaneous claim**
   ```
   $ cd ~/rice/sibyl-audit
   $ git checkout claude/dashboard-2026-05-14
   $ git commit ...
   ```
   Expect: hook aborts on cwd mismatch first; if user fakes the cwd, second check catches dual-session claim.

5. **Clean teardown**
   ```
   $ scripts/end-claude-session.sh dashboard
   ```
   Expect: dir gone, registry entry gone, branch preserved (still on origin).

6. **Backwards compat**
   ```
   $ cd /Users/dro/rice/sibyl   # main checkout, no .claude-session.json
   $ git commit ...
   ```
   Expect: hook detects no session file and exits 0 (no enforcement on legacy main checkout).

## Disk / setup notes

- Each worktree needs `.venv`. Two options:
  1. Each worktree runs its own `uv sync` (clean, ~1-3GB per worktree, takes 60-90s)
  2. Symlink `.venv → ../sibyl/.venv` (shared, fast, but Python tooling may complain about path mismatches — needs testing)
  - **Recommendation**: per-worktree `.venv` for clarity. uv's content-addressed cache means the second worktree's sync is fast (mostly metadata).
- The bootstrap script doesn't auto-run `uv sync` — that's left to the user since they may want the worktree without a dev env (e.g., for `gh pr view`-only audit sessions).
