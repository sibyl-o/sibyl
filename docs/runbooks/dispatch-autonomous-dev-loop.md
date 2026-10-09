# Operator runbook — autonomous dev loop (dispatch)

Operator guide for the **autonomous dev loop**: a PG-backed task queue
(`dispatch_tasks`, migration 019) that drains opted-in `TODOS.md` items into
isolated worktrees, has a headless `claude` implement each one, iterates against
the local CI mirror until green, opens a PR, and conditionally auto-merges
safe-path-only diffs. It exists to spend idle Claude Max-plan quota while you're
away from the keyboard — it waits out usage limits instead of failing on them.

This runbook covers the operator surface: how to **tag** work for the loop,
**install** the Mac launchd supervisor, the **`~/.claude/AUTODEV_DISABLE`** kill
switch, where the **logs** are, and the **failure modes** you'll see. For the
architecture (queue primitive, worker pipeline, `claude_resilient` rate-limit
handling, `automerge` classifier, env knobs) read the subpackage doc:
[`src/sibyl/dispatch/README.md`](../../src/sibyl/dispatch/README.md).

> **Mac-host loop.** The supervisor is a Mac LaunchAgent wrapped in
> `caffeinate -i`. It survives display sleep but **not** lid-close or logout —
> that's the laptop tradeoff. The per-task worker (`scripts/dispatch_worker.py`)
> is host-agnostic and also runs as a gmk oneshot, but the *driver* in this
> runbook is the Mac supervisor.

## Source of truth

- `src/sibyl/dispatch/` — queue (`queue.py`), worker (`worker.py`),
  `claude_resilient.py`, `automerge.py`, `pr_merge_consumer.py`,
  `notify_listener.py`. Full breakdown in the subpackage README above.
- `scripts/todos_to_dispatch.py` — the **feeder** (TODOS.md → queue).
- `scripts/dispatch_worker.py` — the **worker** oneshot CLI/unit wrapper.
- `scripts/auto_dev_supervisor.sh` — the **supervisor** (feeds + drains in a
  window; the LaunchAgent's `ProgramArguments`).
- `deploy/launchd/io.sibyl.autodev.plist` — the **LaunchAgent** definition.
- `migrations/versions/019_dispatch_tasks.py` — the `dispatch_tasks` table.
- `sibyl dispatch …` — operator CLI (`list`/`stats`/`enqueue`/`cancel`/…).

Everything is **opt-in and fail-soft**: nothing is enqueued without an explicit
`(auto-dev)` tag, the worker won't run without `SIBYL_DISPATCH_WORKER=1`, and the
sentinel parks the whole loop.

## Prerequisites

1. **Database.** `dispatch_tasks` is migration 019. Confirm it's applied:
   ```bash
   uv run alembic current        # should be at/after 019
   uv run alembic upgrade head   # if not
   ```
2. **Binaries on PATH.** The worker shells out to `claude` (headless, billed to
   the Max plan — *not* the paid API), `gh` (PR create/merge), `just` (the local
   gate), and `uv`. launchd hands a minimal PATH, so the plist sets one
   explicitly (homebrew + `~/.local/bin`).
3. **`gh` auth.** `gh auth status` must be green — the worker creates and merges
   PRs as you.
4. **A clean `origin/main`.** Each task branches off freshly-fetched
   `origin/main`, so the diff stays scoped to the task.

## 1. Tag work for the loop

The loop only builds items you've **explicitly opted in**. In `TODOS.md`, an
open checkbox item is eligible iff:

- it is unchecked (`- [ ]`),
- it carries a parseable short **code** in bold (`**AD-4 …**`, `**D8 …**`,
  `**CON-OP-4 …**`), which is the idempotency key, and
- it ends with the trailing marker **`(auto-dev)`**.

```markdown
- [ ] **AD-9 (P3) — Test reconciliation balance tolerance.** Create
  tests/unit/execution/test_reconciliation_tolerance.py … (auto-dev)
```

The `(Pn)` priority maps to queue priority (P1→9 … P5→5; higher is claimed
first). **Scope each item to a safe path if you want it to auto-merge** — the
classifier only green-lights `tests/**`, `docs/**`, `**/*.md`, and
`scripts/check_*.py`. Anything touching `src/sibyl/{trading,risk,execution,…}`,
`configs/`, `deploy/`, `alembic/`, or `ocaml/` opens a PR and waits for your
Telegram tap-to-approve (default-deny). Write the brief to be **self-contained**:
the worker hands the agent only that one line plus the repo conventions.

Preview and feed:

```bash
# What would be enqueued (no DB writes):
uv run python scripts/todos_to_dispatch.py --dry-run

# Enqueue eligible items (idempotent — skips codes already queued):
uv run python scripts/todos_to_dispatch.py
```

The supervisor runs the feeder itself every pass, so for unattended operation
you usually just tag items and let it pick them up. To **re-feed** a code that
already has a task, `sibyl dispatch cancel <id>` it first (the feeder skips any
code with a non-cancelled task).

## 2. Install the launchd supervisor (Mac)

```bash
cp deploy/launchd/io.sibyl.autodev.plist ~/Library/LaunchAgents/
# Edit the absolute paths + PATH if your repo / homebrew prefix differ, then:
launchctl load -w ~/Library/LaunchAgents/io.sibyl.autodev.plist
```

The plist hardcodes `/Users/dro/rice/sibyl` and a homebrew PATH — **edit these to
match your machine before loading.** Defaults it sets: `SIBYL_AUTODEV_REPO`,
`CONCURRENCY=3`, active window `HOURS=08-18` `DAYS=1-5` (weekdays), `AUTOMERGE=1`,
`UV_FROZEN=1`. `RunAtLoad` + `KeepAlive` mean it starts immediately and restarts
if it ever exits.

Manage it:

```bash
launchctl kickstart -k gui/$(id -u)/io.sibyl.autodev   # restart (after edits)
launchctl bootout    gui/$(id -u)/io.sibyl.autodev      # stop + unload
launchctl list | grep io.sibyl.autodev                  # is it loaded?
```

To run it by hand instead (no LaunchAgent), wrap it in `caffeinate` yourself:

```bash
caffeinate -i bash scripts/auto_dev_supervisor.sh
```

The supervisor self-limits to its active window so it doesn't fight your evening
sessions: outside `HOURS`/`DAYS` it logs and sleeps `IDLE_SLEEP_S` (default 600s).
Inside the window it tops up the queue from TODOS.md, then runs up to
`CONCURRENCY` workers per drain pass until a full pass finds the queue empty,
then backs off.

## 3. The kill switch — `~/.claude/AUTODEV_DISABLE`

```bash
touch ~/.claude/AUTODEV_DISABLE     # park the loop (no unload needed)
rm    ~/.claude/AUTODEV_DISABLE     # resume
```

When the sentinel exists the supervisor logs `disabled (sentinel … present) —
parked` and sleeps each pass without feeding or draining. It's checked both at
the top of each pass **and** inside the drain loop, so an in-flight pass stops
claiming new tasks promptly (a worker already mid-task finishes its current task
— the sentinel gates *claiming*, it doesn't kill a running `claude`). This is the
fast off-switch: prefer it over `bootout` for "stop building for now," since it
needs no reload to resume.

To hard-stop everything (including a worker mid-task), `launchctl bootout` the
agent; the worktree guard auto-commits and the task requeues on the next run.

## 4. Logs

| Path | What |
|---|---|
| `~/.claude/plans/auto-dev.log` | Supervisor + worker stdout/stderr (window decisions, `worker N → status`, feeder output). The supervisor's own `log()` tees here. |
| `~/.claude/plans/auto-dev.launchd.log` | launchd's `StandardOut/ErrorPath` — crashes before the script's own logging, PATH problems, KeepAlive restarts. |
| `sibyl dispatch list` / `stats` | Authoritative task state (status, retry_count, outcome, pr_url) straight from PG. |
| `gh pr list --author @me` | The PRs the loop opened; `[needs-human]` drafts are the red-gate hand-offs. |

```bash
tail -f ~/.claude/plans/auto-dev.log
sibyl dispatch stats                    # counts by status, last 168h
sibyl dispatch list --status failed     # recent failures
sibyl dispatch list --status in_progress
```

Cross-process status changes also fan out to the ops dashboard live via
`DispatchTasksListener` (LISTEN on `dispatch_tasks_changed`).

## 5. Drive one task by hand (debugging)

Before trusting the supervisor, prove the loop on a single task. The worker is
env-gated so a stray `daemon-reload` can't trigger PR creation:

```bash
# Claim one task, log the brief, requeue it — no claude, no tokens:
SIBYL_DISPATCH_WORKER=1 uv run python scripts/dispatch_worker.py --dry-run

# Run one real task end-to-end (worktree → claude → gate → PR):
SIBYL_DISPATCH_WORKER=1 uv run python scripts/dispatch_worker.py
```

Exit codes: `0` processed a task, `2` queue empty, `3` disabled (gate not set).
`--force` bypasses the `SIBYL_DISPATCH_WORKER=1` gate for manual runs. Note the
worker leaves `SIBYL_AUTODEV_AUTOMERGE` **off** by default — only the supervisor
exports `=1`, so a hand-run worker opens PRs without merging them.

## 6. Failure modes

| Symptom | Likely cause | Remedy |
|---|---|---|
| Supervisor logs `disabled … parked` every pass | `~/.claude/AUTODEV_DISABLE` present | `rm ~/.claude/AUTODEV_DISABLE`. |
| Logs `outside active window` all day | `HOURS`/`DAYS` exclude now | Widen `SIBYL_AUTODEV_HOURS`/`_DAYS` in the plist + `kickstart -k`. |
| Nothing enqueued; feeder says 0 items | No open item carries `(auto-dev)`, or its code is already queued | Tag an item; `cancel` a stale task to re-feed its code. |
| Tasks `failed` with `no_changes` | Agent produced no diff (brief too vague / already done) | `fail(retry=False)` is terminal here — sharpen the brief, re-tag, re-feed. |
| `[needs-human]` draft PRs piling up | Gate stayed red after `SIBYL_AUTODEV_MAX_ITERS` (default 4) fix-up turns | Open the PR's `<details>` gate tail, fix by hand or bump `MAX_ITERS`. |
| Task stuck `in_progress`, no progress in logs | Worker waiting out a Max-plan **usage limit** (by design) | Expected — it sleeps to reset, bounded by `SIBYL_AUTODEV_MAX_WAIT_S` (8h), then requeues `retry=True`. Check the log for `rate_limit`. |
| Worker exits 3 immediately | `SIBYL_DISPATCH_WORKER` not `1` | Set it (the unit/supervisor do; hand-runs need it or `--force`). |
| PR opened but never merges | Diff not safe-path, or CI red, or `AUTOMERGE` off | Non-safe diffs are tap-to-approve via Telegram → `pr_merge_consumer`, which merges only through `merge_gate.gated_merge`: outside the quiet windows, with a `PANEL-VERDICT: MERGEABLE` for the current head (else the action records the refusal; confirm again later). Check `gh pr checks`. |
| launchd never starts the script | Bad path / PATH in plist | Read `auto-dev.launchd.log`; fix absolute paths; `kickstart -k`. |
| Lockfile churn in a PR diff | `uv run` rewrote `uv.lock` | Worker discards lock churn + sets `UV_FROZEN=1`; confirm the env var is exported. |
| Same task retried forever | — | It won't: `fail(retry=True)` stops at `MAX_RETRIES` (2), then terminal. |

When in doubt: `touch ~/.claude/AUTODEV_DISABLE`, inspect `sibyl dispatch list`,
fix, then `rm` the sentinel.

## Safety envelope (why this is allowed to run unattended)

- **Opt-in only** — nothing runs without the `(auto-dev)` tag *and*
  `SIBYL_DISPATCH_WORKER=1`.
- **Isolated worktrees** — every task is a fresh worktree off `origin/main`; the
  PreToolUse git-guard keeps the primary checkout read-only.
- **Default-deny merge** — `automerge.classify_diff` only green-lights docs /
  tests / `scripts/check_*.py`; everything trading-adjacent waits for an explicit
  operator tap (the repo has no free-tier branch protection — this classifier
  *is* the gate).
- **Billed to Max, not API** — the worker strips `ANTHROPIC_API_KEY` from the
  `claude` subprocess env, so a rate-limit means *wait*, never *degrade to a paid
  fallback*.
- **Two off-switches** — the `AUTODEV_DISABLE` sentinel (soft park) and
  `launchctl bootout` (hard stop).
