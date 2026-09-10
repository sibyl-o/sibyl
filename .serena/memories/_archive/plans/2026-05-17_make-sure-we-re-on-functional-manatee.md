# Plan — Get back on `main`

## Context

Last turn I confirmed we were on `main`, but a parallel Claude Code session
(same checkout, no worktree isolation) silently switched this shell to
`feat/phase-b-checks-batch-v2` between turns. This is the exact branch-switch
collision pattern documented in `feedback_branch_switch_hook_collision` /
`docs/parallel-sessions.md`.

Current state:

- Branch: `feat/phase-b-checks-batch-v2` @ `56d0e4c3` (local-only, pre-squash version of PR #148)
- `origin/main` @ `7bae20ec` = same work, squash-merged as PR #148
- Local `main` is whatever it was last fetch — at minimum behind by the 4 PRs since 3a9f6098
- Working tree carry-overs: `M uv.lock` + three untracked `.serena/memories/plans/*.md` files (safe to ride along — they don't exist on main and don't touch `uv.lock`'s pristine version)

Goal: end on local `main` synced to `origin/main`, with the carry-over files
still present (they're session scratch, not branch-owned).

## Approach

Three commands, no edits to tracked files:

1. `git checkout main`
   — Untracked plan files + the unstaged `uv.lock` modification will follow,
     since neither collides with main's tree.
2. `git pull --ff-only`
   — Fast-forwards local main to `origin/main` (7bae20ec). `--ff-only` refuses
     to silently create a merge commit if the parallel session pushed local
     work to main.
3. `git status && git log --oneline -3`
   — Confirms HEAD == `origin/main`, branch == `main`, working tree carries
     the same uv.lock + plan files as before.

## What I'm NOT doing

- Not stashing or discarding `uv.lock` / plan files. The user hasn't asked.
  They're untracked + unstaged and will follow the checkout safely.
- Not deleting `feat/phase-b-checks-batch-v2` even though its work is now in
  `origin/main` via squash. That's a separate cleanup decision (would normally
  go through `commit-commands:clean_gone` after `git fetch -p`).
- Not creating a worktree. The user asked for a simple branch switch, not a
  reorganization. The parallel-session risk persists, but mitigating it is out
  of scope for this turn.

## Verification

```
git branch --show-current        # → main
git rev-parse HEAD                # → 7bae20ec (== origin/main)
git status --short                # → M uv.lock + 3 untracked plan files (unchanged)
```

## Critical files

None modified. This is a branch-state change only.
