End a Claude Code session: push the work, tear down the worktree, and deregister it.

Usage:
- `/end-session` — end the current session (auto-detect tag from the worktree)
- `/end-session <tag>` — end a named session explicitly
- `/end-session --pr` — also open a draft PR after pushing
- `/end-session --keep-branch` — keep the local branch after pushing (default deletes it; work stays on origin)

This wraps `scripts/end-claude-session.sh <tag> [--pr] [--keep-branch]`, which:
1. **Aborts if the worktree is dirty** (no auto-commit — you decide what to commit), if HEAD is detached (a
   paused rebase, a checkout of a commit), or if the branch has no commit yet (unborn): finish or abort that
   first. The last two refuse before `origin` is asked.
2. Pushes unpushed commits to `origin` (so the work is durable even after teardown). What `origin` holds is read
   from `origin` itself, once (`git ls-remote` of the full `refs/heads/<branch>` and `refs/heads/main`), never from a
   local tracking ref: those can be stale in either direction (`fetch.prune` is unset; a force-push back, a branch
   re-created elsewhere, or a rewound main), and a new session's `@{u}` is `origin/main` anyway. A tip this clone
   lacks is fetched first, and if it cannot be, the script refuses. A branch on `origin` is pushed if it has commits
   `origin`'s lacks; a refused push (a diverged branch) exits 1 before the teardown. A branch not on `origin` that has
   commits beyond `origin`'s main asks GitHub (`gh`, required there) whether its PR already merged or closed: a
   squash merge deletes the remote branch, and pushing again would re-create it (#2347). If `origin` or gh cannot
   be asked, it refuses with exit 1 and leaves the worktree in place.
3. Optionally opens a draft PR against `main` (`--pr`). It skips, with the reason, when there are no commits beyond `origin/main`,
   when the branch's PR already merged or closed at or after the tip (it asks gh even when the branch is live), or
   when gh cannot say.
4. `git worktree remove`s the worktree (it `cd`s to the main checkout first).
5. Deletes the local branch unless `--keep-branch`, once its work is safe: on origin (the remote ref lives until
   its PR merges), in a merged PR, or no commits beyond `origin/main`. A branch whose remote branch is gone and whose
   PR was closed unmerged is kept: its work is nowhere else.
6. **Deregisters the session from `~/.claude/plans/active-sessions.json`** — the Sibyl-specific bit.

## Relationship to `/finishing-a-development-branch`

They are complementary — don't reimplement one with the other:
- **`/finishing-a-development-branch`** (superpowers skill) decides *how to integrate*: verify tests → present merge / PR / keep / discard → execute. It deliberately leaves host/registry state alone.
- **`/end-session`** (this command) does the *mechanical Sibyl teardown* after that decision: push, remove worktree, delete branch, **deregister from the session registry**.

If the user hasn't yet decided merge-vs-PR-vs-keep, run `/finishing-a-development-branch` first for the decision, then come back here for the teardown. If they've already pushed/opened a PR (the common case), skip straight to teardown.

## Two worktree schemes — pick the right teardown

| Created by | Path | Branch | In `active-sessions.json`? | Teardown |
|---|---|---|---|---|
| `scripts/new-claude-session.sh <tag>` (the `sibyl <tag>` alias) | `../sibyl-<tag>` | `claude/<tag>-DATE` | yes | **`end-claude-session.sh <tag>`** (this command) |
| Harness `EnterWorktree` / `sibyl` bare alias | `.claude/worktrees/<name>` | `worktree-<name>` | no | **`ExitWorktree` with `action: "remove"`** (+ `just session-gc` if a stale entry lingers) |

`end-claude-session.sh` only knows about the `../sibyl-<tag>` layout (it computes `worktree_dir="$parent_dir/${repo_name}-${tag}"`). For a `.claude/worktrees/<name>` worktree, use `ExitWorktree` — the script will report "worktree dir not present" and only clean the registry.

## Steps

### 1. Detect the session and resolve the tag

```bash
git rev-parse --show-toplevel        # which worktree are we in?
git branch --show-current            # claude/<tag>-DATE  vs  worktree-<name>
git worktree list                    # cross-check the layout
```

- Branch `claude/<tag>-DATE` under `../sibyl-<tag>` → this is an `end-claude-session.sh` session; the `<tag>` is the suffix.
- Branch `worktree-<name>` under `.claude/worktrees/` → harness worktree; use `ExitWorktree` (see the table), not the script.

If the tag is ambiguous, ask the user rather than guessing.

### 2. Ensure the work is committed and pushed

The script **aborts on any uncommitted change** — so check first:

```bash
git status --short
```

If dirty: do the doc-sync check (see CLAUDE.md "Documentation Sync"), then commit. Note the **`sync-before-commit` hook denies the agent's `git commit`** — have the user run it via the `!` prefix in the session shell:

```
!git commit -m "<message>"
```

Then verify the local CI mirror if the change is non-trivial: `just pre-push`.

### 3. Run the teardown

**`../sibyl-<tag>` session:**
```bash
scripts/end-claude-session.sh <tag>                 # push + remove worktree + delete branch + deregister
scripts/end-claude-session.sh <tag> --pr            # ...and open a draft PR
scripts/end-claude-session.sh <tag> --keep-branch   # ...but keep the local branch
```

**`.claude/worktrees/<name>` harness session:** use `ExitWorktree` with `action: "remove"` (it refuses if there are uncommitted/unmerged changes unless `discard_changes: true` — confirm with the user first). Then sweep any stale registry entry:
```bash
./scripts/gc-claude-sessions.sh --apply
```

### 4. CWD gotcha

You cannot `git worktree remove` the worktree you're standing in. The script `cd`s to the main checkout internally, and the harness recovers the calling shell's CWD to the main repo afterward — if a follow-up command errors with "Working directory … was deleted", just re-issue it from the recovered directory.

## Report

After teardown, confirm:
- Branch + commit pushed to origin (and PR URL if `--pr` or already open).
- Worktree removed; local branch deleted or kept.
- Registry deregistered (or swept via `session-gc`).
- Working tree clean; nothing else outstanding.
