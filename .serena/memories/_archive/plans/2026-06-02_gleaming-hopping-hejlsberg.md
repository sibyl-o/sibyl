# Autonomous recursive dev loop for Sibyl

## Context

You run 4–6 parallel Claude Code sessions but can't nurse them during your dayjob, and
API rate-limiting crashes sessions that were working fine. You want Claude Code to grind
Sibyl's backlog unattended, survive rate limits by waiting/retrying instead of dying, and
productively burn the Max-20x quota that sits idle while you're at work.

**Good news: ~70% of the scaffold already exists.** The plan extends it rather than building new:

- `src/sibyl/dispatch/queue.py` — PG-backed `DispatchQueue` with atomic
  `SELECT … FOR UPDATE SKIP LOCKED` (N workers never claim the same task). Reuse as-is for durable state.
- `src/sibyl/dispatch/worker.py` — already does claim → `new-claude-session.sh` worktree →
  `claude -p` headless (with `ANTHROPIC_API_KEY` stripped so it bills your **Max plan**, not the
  paid API) → push → `gh pr create`.
- `scripts/new-claude-session.sh` / `end-claude-session.sh --pr` — worktree + draft-PR helpers.
- `justfile :: pre-push` — the local CI mirror (ruff, mypy-changed, pytest-changed, config
  validate, drift checks, OCaml). This is the gate.
- `TODOS.md` — a rich curated backlog (`- [ ]` items D14, D17, LV-1…4, CON-OP-4, several
  operator follow-ups) with file:line evidence. Work source.
- `scripts/claude_invoke.py` — circuit-breaker + API-key-strip pattern to mirror.

**The three gaps = your exact pain points:**

1. **No rate-limit-aware retry.** `worker.py:_run_claude` (line 195) treats *any* non-zero exit
   as failure → immediate retry (max 2, no backoff). A 5-hour-limit / `overloaded` / 429 burns a
   retry and fails the task. This is the "crash that kills a working session."
2. **No recursive iterate-to-green.** Each task gets exactly *one* `claude -p` turn; whatever it
   produced becomes a PR — no test gate, no feeding failures back. PRs land red, you still babysit CI.
3. **No always-on feeder/orchestration** turning `TODOS.md` items into queue entries and keeping
   workers fed.

**Decisions (locked):** Host = **Mac**. Autonomy = **auto-merge only when full CI green AND diff
touches safe paths**, else draft PR for human merge. Work source = **curated `TODOS.md` → queue**.

---

## Component 1 — Rate-limit-aware claude runner  `scripts/claude_resilient.py`

The universal fix; helps every headless invocation. A function `run_claude_resilient(brief, *, cwd,
resume=False)` wrapping `claude -p` that:

- Invokes with `--output-format json --dangerously-skip-permissions` (unattended; worktree-isolated,
  PreToolUse git-guard still protects main). Parse the JSON result envelope (`is_error`, `subtype`,
  `result` text) — robust; **fall back** to text-regex on stderr/stdout.
- **Classifies the failure**:
  - *rate/usage limit* — patterns: `usage limit`, `rate_limit`, `429`, `Claude usage limit reached`,
    a `resets at <time>` clause → parse the reset timestamp if present, **sleep until reset + jitter**;
    else exponential backoff (5m → 10m → 20m, cap 60m).
  - *overloaded / 529 / transient* — short backoff (30s → 2m → 5m).
  - *hard error* (bad prompt, tool crash) — no retry, surface.
- Bounded total wall-clock (`SIBYL_AUTODEV_MAX_WAIT_S`, default 8h) so it can never hang forever.
- Returns a structured result: `{status: ok|rate_limited_gaveup|hard_error|no_output, text, waited_s}`.
- `resume=True` → `claude --continue -p <followup>` to keep session context across iterations.
- Reuse the env-scrub from `claude_invoke.py` / `worker.py:200` (`env.pop("ANTHROPIC_API_KEY")` +
  `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_API_KEY`) so it stays on the Max subscription.
- **No Ollama fallback** here — Ollama can't be trusted to edit this codebase; on rate-limit we *wait*.

## Component 2 — Recursive iterate-to-green loop  (extend `dispatch/worker.py::_execute`)

Inside the claimed task's worktree:

1. **Turn 1**: `run_claude_resilient(<brief + repo conventions + "implement, then run `just pre-push`
   and make it pass">)`.
2. **Independent gate** — *we* run `just pre-push` ourselves (don't trust the agent's self-report).
   Capture exit code + tail of output.
3. **Iterate**: while gate red and `iter < SIBYL_AUTODEV_MAX_ITERS` (default 4):
   `run_claude_resilient("`just pre-push` still failing:\n<tail>\nFix it.", resume=True)` → re-run gate.
4. **Green** → stage/commit stragglers, push, open PR (reuse `worker.py::_open_pr`).
   **Still red after N** → push branch + open **draft** PR titled `[needs-human] …` with the failing
   tail in the body, mark the task `failed(retry=False)` so it isn't re-attempted blindly.

Keep the existing oneshot semantics intact (gmk's `sibyl-dispatch-worker.service` keeps working);
the iterate loop is additive.

## Component 3 — Path classifier + conditional auto-merge  `src/sibyl/dispatch/automerge.py`

`classify_diff(changed_paths) -> "safe" | "needs_human"`:

- **safe allowlist** (auto-merge eligible): `tests/**`, `docs/**`, `**/*.md`, `scripts/check_*.py`.
- **needs_human** (everything else, explicitly): `src/sibyl/{trading,risk,execution,markets,exchanges}/**`,
  `src/sibyl/domains/*/model.py`, `configs/*.toml`, `deploy/**`, `alembic/**`, `*.proto`, OCaml `ocaml/**`.
- Default-deny: any path not on the safe allowlist ⇒ `needs_human`.

After a green PR is opened: if `classify_diff == safe`, poll `gh pr checks <pr> --watch` (full CI,
not just local) and on **all-green** run `gh pr merge --squash --delete-branch`. Else leave as draft.
Respects the §C8 branch-protection waiver (TODOS.md) — since GitHub-side protection is off on the
free tier, **this classifier + CI-green check is the merge gate**. Conservative by design; widen the
allowlist later once you trust it.

## Component 4 — TODOS.md feeder  `scripts/todos_to_dispatch.py`

- Parse `TODOS.md` for open `- [ ]` items carrying an explicit opt-in marker you add to the line —
  proposed sentinel: a trailing `(auto-dev)` tag. Keeps **you** in control of what it builds.
- Idempotency key = the item code (`D14`, `D17`, `CON-OP-4`, …). Skip if a non-terminal dispatch
  with that `payload.todo_key` exists, or a merged PR references it.
- `enqueue(parent_session="auto-dev", subtask_brief=<item text + its file:line evidence>,
  payload={"todo_key": "D14"}, priority=<P-level>)`.
- `--dry-run` prints what it would enqueue without writing.

## Component 5 — Mac supervisor  `scripts/auto_dev_supervisor.sh` (+ LaunchAgent)

- Wrapped in **`caffeinate -i`** so the loop survives display sleep (laptop lid-closed/logout still
  stops it — documented limitation of the Mac choice).
- Loop: run feeder → for up to `SIBYL_AUTODEV_CONCURRENCY` (default 3, ≤ your 4–6 manual ceiling so
  you can still work) spawn `worker.run_once()` calls (each claims one task, iterates to green, opens/
  merges). When the resilient runner reports `rate_limited_gaveup`, the supervisor also sleeps.
- **Schedule window** `SIBYL_AUTODEV_HOURS` (default `08-18` weekdays = dayjob hours) so it fills idle
  quota and backs off evenings when you're driving interactively (shared Max quota).
- **Kill switch**: sentinel `~/.claude/AUTODEV_DISABLE` halts the loop next iteration;
  `DispatchQueue` rows can be `cancel`'d to drain.
- Durable state lives in the `dispatch_tasks` PG table; logs to `~/.claude/plans/auto-dev.log`.
- Install as a `launchd` LaunchAgent (`~/Library/LaunchAgents/io.sibyl.autodev.plist`, `RunAtLoad` +
  `KeepAlive` while logged in). Start manually first: `caffeinate -i bash scripts/auto_dev_supervisor.sh`.

---

## Safety envelope (trading system — non-negotiable)

- Worktree isolation only; never the main checkout (PreToolUse `_claude_git_pretool.sh` enforces).
- Auto-merge requires **full CI green AND safe-path-only diff**. Trading/risk/execution/exchanges/
  configs/deploy/alembic/OCaml ⇒ draft PR, human merge.
- Never deploy, never touch live config, never start a live trader.
- Concurrency capped below your manual ceiling; daytime window; sentinel kill switch.

## Files

**New:** `scripts/claude_resilient.py`, `src/sibyl/dispatch/automerge.py`,
`scripts/todos_to_dispatch.py`, `scripts/auto_dev_supervisor.sh`,
`~/Library/LaunchAgents/io.sibyl.autodev.plist`.
**Modified:** `src/sibyl/dispatch/worker.py` (swap `_run_claude` → resilient runner; add iterate-to-green
+ automerge call). **Reuse:** `dispatch/queue.py`, `new-claude-session.sh`, `end-claude-session.sh`,
`justfile::pre-push`, env-scrub from `claude_invoke.py`.
**Tests:** `tests/unit/dispatch/test_claude_resilient.py` (rate-limit detection on sample envelopes +
stderr strings, reset-time parse, backoff cap, wall-clock bound), `test_automerge.py` (allowlist
classifier — safe vs needs_human per path), `test_todos_to_dispatch.py` (open-item parse + `(auto-dev)`
marker + idempotency key).

## Verification (end-to-end)

1. `claude --version` and a one-shot `echo hi | claude -p --output-format json` to confirm headless
   works on Mac on the Max plan.
2. `uv run pytest tests/unit/dispatch/ -o "addopts=" -q` — the three new test modules pass.
3. Rate-limit unit proof: feed `claude_resilient` a stubbed subprocess returning a synthetic
   `usage limit … resets at` envelope; assert it computes the right sleep and returns
   `rate_limited_gaveup` once past the wall-clock bound (mock the clock; no real sleeping).
4. Feeder dry-run: tag one trivial **docs-only** item in `TODOS.md` with `(auto-dev)`, run
   `uv run python scripts/todos_to_dispatch.py --dry-run` — confirm it would enqueue exactly that item.
5. Single live cycle: enqueue that docs item, run `python -c "from sibyl.dispatch.worker import
   run_once; print(run_once())"` once — confirm worktree created, `just pre-push` ran, green draft/PR
   opened, and `classify_diff` returns `safe` so auto-merge is eligible (dry-run the merge first with
   `gh pr merge --squash` omitted / `--auto`).
6. Supervisor smoke: `SIBYL_AUTODEV_CONCURRENCY=1 SIBYL_AUTODEV_HOURS=00-23 caffeinate -i bash
   scripts/auto_dev_supervisor.sh` for one pass; confirm log + dispatch-table transitions; touch
   `~/.claude/AUTODEV_DISABLE` and confirm it halts.
