# Dispatch — Autonomous Dev Loop

PG-backed durable task queue for multi-agent autonomous development. A
**dispatcher** session enqueues self-contained sub-task briefs; one or
more **worker** sessions claim them atomically, implement each in an
isolated git worktree, iterate against the local CI mirror until green,
open a PR, and conditionally auto-merge — all while waiting out Claude
Max-plan rate-limits instead of failing on them.

The queue is "Pattern C" from the multi-agent dispatch design and shares
its primitive (`BIGSERIAL` id + JSONB payload + status enum + atomic
`SELECT ... FOR UPDATE SKIP LOCKED` claim + `pg_notify` trigger) with
[`research.queue`](../research/queue.py) (migration 008) and
[`chat_ops.actions`](../chat_ops/actions.py) (migrations 009/010). The
table is created by **migration 019** (`migrations/versions/019_dispatch_tasks.py`).

## Pipeline

```
 TODOS.md (auto-dev)          dispatcher session
        │                            │
        ▼  todos_to_dispatch.py      ▼  DispatchQueue.enqueue()
   ┌──────────────────────────────────────────────┐
   │            dispatch_tasks  (Postgres)         │
   │   queued → claimed → in_progress              │
   │                    ↘ completed | failed       │
   │                    ↘ cancelled (manual)       │
   └──────────────────────────────────────────────┘
        │ claim_next()  (FOR UPDATE SKIP LOCKED)
        ▼
   ┌─────────────────── worker.run_once() ─────────────────────┐
   │ 1. mark_in_progress                                       │
   │ 2. new-claude-session.sh  → isolated worktree off origin/main
   │ 3. IMPLEMENT turn   ── run_claude_resilient() ───┐        │
   │ 4. no changes? → fail(retry=False)               │ rate- │
   │ 5. ITERATE-TO-GREEN: `just pre-push`             │ limit │
   │    while red & iters < MAX_ITERS:                │ aware │
   │        run_claude_resilient(resume=True) ────────┘        │
   │ 6. push branch + `gh pr create`                          │
   │ 7. automerge.maybe_automerge()  (safe-path + green CI)   │
   │ 8. complete() / fail() + record outcome                  │
   └──────────────────────────────────────────────────────────┘
        │ not auto-merged → Telegram tap-to-approve
        ▼
   pr_merge_consumer.consume_pending_prs()  →  merge_gate.gated_merge / gh pr close
```

Cross-process status changes fan out to the ops dashboard in real time via
`DispatchTasksListener` (LISTEN on `dispatch_tasks_changed`).

## Modules

| Module | Purpose |
|--------|---------|
| `queue.py` | `DispatchQueue` CRUD + `DispatchTask` dataclass over the `dispatch_tasks` table. Atomic `claim_next` (`FOR UPDATE SKIP LOCKED`), `enqueue`/`complete`/`fail(retry=…)`/`cancel`, `list_tasks`/`stats`. No JSON fallback — operational state always goes through PG. |
| `worker.py` | `run_once()` — claim one task → claude → iterate-to-green → PR → conditional auto-merge. Oneshot by default. When the queue is empty it runs an idle `reconcile` pass (below). |
| `claude_resilient.py` | Rate-limit-aware wrapper around headless `claude -p`. Classifies each turn (`ok`/`rate_limit`/`overloaded`/`hard_error`/`no_output`) and sleeps out usage limits / transient overloads. |
| `automerge.py` | Pure `classify_diff` safe-path classifier + `maybe_automerge` (blocks on green CI, then `gh pr merge --squash`). Default-deny. |
| `reconcile.py` | **Idle-time PR self-healing.** When the worker has no task to claim, scans its own still-open PRs: reruns unrelated-shard CI **flakes** once (`gh run rerun --failed`), merges any that went green (safe-path + automerge), and escalates **genuine** failures. Pure `classify_failure`/`decide`; merge gate is independent of the flake classifier (never merges while any check is red). Closes the gap where a flake left a green-able PR stuck red until a human reran it. |
| `pr_merge_consumer.py` | Applies operator-confirmed/denied `PR` chat-actions: ✅ merges through `monitoring/merge_gate.gated_merge` (the dashboard button's gate: quiet windows, a `PANEL-VERDICT: MERGEABLE` for the current head, safe-merge pinned to it; a refusal is the action's recorded error), ❌ closes via `gh`. Runs every 60s via `sibyl chatops consume`. |
| `notify_listener.py` | `DispatchTasksListener` — daemon thread that LISTENs on `dispatch_tasks_changed` and forwards to the dashboard's in-process event bus. |
| `plan_seed.py` | **Merged-plan intake** (pilot, proposal 2026-09-09 step 6). `sibyl dispatch seed --plan <path> --class <docs\|tests\|lint\|code>` turns the unchecked `- [ ]` lines of a plan under `docs/superpowers/plans/*.md` or `.claude/handoff/<date>/master_plan.md` into queue rows stamped `{source, source_sha, task_hash, task_index, line_no, class, seeded_at, acked_at}`; `subtask_brief` = pointer to the plan + the task line + the plan's `## Global Constraints` block. Refuses (exit 2) a dirty/untracked/off-path file **and one whose blob `origin/main` does not carry** — a commit is the agent's own act, so the operator's merge is the authorization. Idempotent on `(source, sha256(normalized task line))`, so ticking a box does not renumber and re-run the rest; a dropped line's still-QUEUED row is cancelled `plan_superseded`, an in-flight one is reported instead. |
| `batch_report.py` | **The daily batch the operator merges from** (pilot). `sibyl dispatch batch-report [--since-hours 24] [--json] [--post]`: one row per open autodev PR (head `claude/dispatch-<id>-*` OR label `auto-dev`) — age, `classify_diff` over the COMPLETE paginated path list (destinations **and** rename sources), CI state (fail-closed like `reconcile.decide`), whether an allowlisted author left a head-bound panel record, and the queue row's `class`/`source`. Verdict `merge` ONLY IF safe ∧ CI green ∧ that record ∧ a listing proven exhaustive, else `hold` with every failing leg named. EVERY open autodev PR is evaluated; `--since-hours` only annotates which are new. **Never merges, readies, comments or closes**; `--post` sends the plain-text rendering through the verdict-shepherd `TelegramTransport` (no new channel). No timer ships — see "Pilot mode". |
| `draft_sweep.py` | **Draft-rot escalation** (observe-only, ADR-005). DRAFT PRs are invisible to both `automerge` and `reconcile`, so a fix needing a human decision has no aging alarm — the 2026-07-09 audit found the same incident ticketed twice (OPS #2146→#2160) while its fix (#1204) rotted as a draft. Daily `sibyl dispatch sweep-drafts` (`sibyl-dispatch-draft-sweep.timer`, 13:10 UTC) flags dispatch drafts older than `SIBYL_DRAFT_SWEEP_STALE_HOURS` (48h) and any pair of open drafts with overlapping changed files (likely re-ticketed duplicates): WARNING logs + one webhook summary + ONE marker-deduped PR comment (fail-closed — comment-lookup failure means no comment, never spam). Artifact `data/dispatch_draft_sweep.json`. One opt-in actuation, `SIBYL_DRAFT_SWEEP_AUTOREADY=1` (default OFF): a stale, NON-overlapping draft whose *remote* CI is fully green and whose diff is safe-path per `automerge.classify_diff` has outlived its needs-human reason (drafts exist because the LOCAL gate was red; green remote CI means the redness didn't reproduce) — it's flipped to ready and the existing reconcile/automerge gates own the merge. The sweep itself never merges/closes. |

## Lifecycle and status arc

`queued → claimed → in_progress → (completed | failed)`, plus a manual
`cancelled`. `TERMINAL_STATUSES = {completed, failed, cancelled}`. The
worker maps its result to one of: `completed`, `failed`, `retried`,
`no_changes`, `needs_human`, `dry_run`.

- **`fail(retry=True)`** requeues the row (`status='queued'`,
  `retry_count+1`, worker cleared) so a later window retries it. Used for
  rate-limit give-ups and uncaught exceptions while `retry_count < MAX_RETRIES` (2).
- **`fail(retry=False)`** is terminal. Used when the agent produced no
  changes (retrying won't help) or the gate stayed red after `MAX_ITERS`
  fix-up turns (handed off as a `[needs-human]` draft PR).

## Worker: claim → iterate-to-green → PR

`run_once()` claims one task and runs the whole pipeline inside a single
`try/except` so any uncaught exception becomes `fail()` (with retry while
under `MAX_RETRIES`). Key steps in `worker._execute_inner`:

1. **Fresh worktree off `origin/main`.** `_make_worktree` fetches
   `origin/main` first, then runs `scripts/new-claude-session.sh
   dispatch-<id> origin/main` so the diff is scoped to the task (a stale
   local `main` would balloon the diff and inherit unrelated gate
   failures). The worktree (+ local branch) is always removed in a
   `finally`; the work is already pushed to origin, so the locals are
   disposable and a same-id retry recreates cleanly.
2. **Implement turn** via `run_claude_resilient(_implement_brief(...))`.
3. **No changes?** `fail(retry=False)` → `no_changes`.
4. **Iterate-to-green:** run `just pre-push` ourselves; while it's red and
   `iters < SIBYL_AUTODEV_MAX_ITERS`, resume claude (`resume=True`) with
   the failing tail (`_GATE_TAIL_CHARS = 4000`) and re-run the gate. If
   `just` isn't installed the gate is skipped (server CI still gates).
   `UV_FROZEN=1` is set for the gate so `uv run` can't rewrite `uv.lock`.
5. **Push + PR.** Lockfile churn from `uv run` is discarded first
   (`_discard_lockfile_churn`) so it never leaks into the diff or flips
   the auto-merge classifier. Red gates open a `--draft` `[needs-human]`
   PR with the gate tail in a `<details>` block.
6. **Conditional auto-merge** (below), then record a structured `outcome`
   (commit, branch, files touched, `gate_green`, `gate_iters`,
   `merge_action`) and `complete()` / `fail()`.

The worker shells out to `claude` directly (not `scripts/claude_invoke.py`):
the Ollama fallback can't make file edits, so on a rate-limit we **wait**
rather than degrade.

## `claude_resilient` — rate-limit handling

The single biggest unattended failure mode is a Max-plan **usage limit**
or a transient **overloaded** error mid-task. A bare `subprocess.run`
treats any non-zero exit as a hard failure and burns a retry immediately.
`run_claude_resilient` replaces that with a classify-and-wait loop:

1. Invokes `claude -p` with `--output-format json` and
   `--dangerously-skip-permissions` (unattended; the worktree + the
   PreToolUse git-guard are the safety envelope). The subprocess env
   strips `ANTHROPIC_API_KEY` & friends (via
   `learning.claude_print_invoker.claude_subprocess_env`) so the call
   bills the operator's Max plan, **not** the paid API.
2. **Classifies** the outcome from the JSON envelope (`is_error` /
   `api_error_status`) *and* a text-regex fallback over stdout/stderr:
   `ok` / `rate_limit` / `overloaded` / `hard_error` / `no_output`.
   Rate-limit is checked before overloaded so "usage limit" wins over a
   co-occurring "overloaded"; auth/credit errors are `hard_error` (waiting
   won't fix them). A clean, non-error turn is **not** scanned for
   rate/overload keywords — so an agent legitimately *describing* a
   "timeout" or "retry" in its result prose can't false-trip a backoff.
3. On **`rate_limit`** it parses any `resets at <time>` / `resets in N`
   clause (`parse_reset_seconds`) and sleeps until the reset, else uses
   the exponential `_RATE_BACKOFF` ladder; **`overloaded`** uses the
   shorter `_OVERLOAD_BACKOFF` ladder. Both add up to `_MAX_JITTER_S` of
   jitter.
4. **Bounds total wall-clock** at `SIBYL_AUTODEV_MAX_WAIT_S` (default 8h):
   once the *next* required wait would push cumulative sleep over budget,
   it returns `status="rate_limited_gaveup"` and the worker requeues the
   task (`fail(retry=True)`) for a later window.

Everything is dependency-injected (`runner` / `sleep_fn` / `now_fn` /
`jitter_fn`) so the retry/backoff/reset-parse logic is unit-testable with
no real subprocesses and no real sleeping.

## `automerge` — safe-path classifier

Sibyl trades real capital under an ADR/gate culture, and the repo has **no
GitHub-side branch protection** on the free tier (TODOS.md §C8 waiver). So
this classifier + a CI-green check *is* the merge gate — conservative and
**default-deny**.

`classify_diff(changed_paths)` returns `"safe"` iff **every** changed path
is auto-merge eligible, else `"needs_human"` (empty input → `needs_human`):

- **Safe:** `tests/**`, `docs/**`, any `**/*.md`, and `scripts/check_*.py`
  (the additive lint/drift guards only).
- **Never auto-merge** (documented in `_DANGER_PREFIXES`): `src/sibyl/trading/`,
  `risk/`, `execution/`, `markets/`, `exchanges/`, plus `configs/`,
  `deploy/`, `alembic/`, `ocaml/` — and anything else not on the allowlist.

`maybe_automerge` classifies → (if not safe) leaves a draft → blocks on
full CI via `_wait_for_ci` (`gh pr checks --watch`, tolerating the
just-opened-PR "no checks reported" registration race) → on green,
`gh pr merge --squash`. The worker only calls it when
`SIBYL_AUTODEV_AUTOMERGE=1` **and** the local gate is green — otherwise it
would block the worker on `--watch` (~25 min) for a PR it won't merge.

**Complement mode:** safe + green PRs merge silently; everything else
(non-safe diff, red gate, CI red) opens the PR and pings the operator for
a Telegram tap-to-approve (`_maybe_request_pr_approval` → `chat_ops`
substrate). `pr_merge_consumer` then applies the ✅/❌ decision.

**In-loop pre-review (`pr_review.py`, step 5b):** once the PR is open — and
before the operator ping — the worker can post an automatic expert-panel
review as a PR comment (gated OFF by `SIBYL_AUTODEV_PR_REVIEW=1`). This is
the PR #1738 precondition for ever re-expanding the automerge allowlist:
4 of 4 bot PRs (including a test-only PR that classified SAFE) needed
panel-found fixes, so every bot PR now gets a skeptical read before a human
spends attention on it. `review_pr` is a pure-ish orchestrator with both
seams injected — the panel (`default_panel_fn` → `claude --print` via
`claude_print_invoker.call_llm`, the shared headless-LLM contract) and the
gh CLI (`gh pr comment --body-file`, never inline). It is advisory and
fail-soft end to end: an oversized diff (over
`SIBYL_AUTODEV_PR_REVIEW_MAX_LINES`), a panel outage, or a gh failure all
degrade to "no review comment", never failing the delivered task. The
review prompt demands a per-finding severity tag + an explicit verdict
line, and the comment ends with a machine-greppable marker
(`<!-- review: critical=0 high=1 medium=3 low=2 -->`) so a future automerge
gate can parse CRITICAL/HIGH counts — that wiring is deliberately **not**
done here (parsing contract only).

## Pilot mode (proposal 2026-09-09 step 6 — minimal autonomy)

What holds, and where:

- **WIP = 1** — by fleet shape, not a knob: one non-templated
  `sibyl-dispatch-worker.service` (`--max-tasks 1`), one
  `sibyl-dispatch-listener.service` driver that `_drain`s serially, no worker
  timer alongside it. Pinned by `tests/unit/dispatch/test_pilot_units.py`.
  (`scripts/auto_dev_supervisor.sh`'s `SIBYL_AUTODEV_CONCURRENCY` is the
  Mac-only manual driver and is outside the fleet.)
- **No auto-merge** — twice over: `automerge.AUTOMERGE_SUSPENDED = True` in
  code and `SIBYL_AUTODEV_AUTOMERGE=0` in both driver units. Nothing in the
  pilot adds a third switch or weakens either.
- **Input from MERGED artifacts** — `sibyl dispatch seed` (above).
  "Committed" is not an authorization boundary: an agent can commit a plan in
  its own worktree and seed itself work. The gate is that `origin/main`
  carries exactly the plan's HEAD blob at that path, so the operator's MERGE
  is the authorization. Rows key on `(source, sha256(normalized task line))`,
  so ticking one box does not renumber — and therefore re-run — everything
  below it; a line the reviewed plan no longer contains has its still-QUEUED
  row cancelled `plan_superseded`, while a `claimed`/`in_progress` row is
  left alone and reported as `in_flight` (a running worker has no
  cancellation channel, so cancelling it only orphans the PR it opens).
- **Claim-time filter** (`queue.claim_next`, the ONLY hot-path change) — two
  env predicates read at call time and applied as SQL `WHERE` terms of the
  `FOR UPDATE SKIP LOCKED` claim (JSONB payload; a rejected row is never
  locked; migration 067 adds the `(payload->>'class')` expression index that
  makes the class predicate sargable): `SIBYL_AUTODEV_PILOT_CLASSES` (comma
  list; unset = filter off; set = only rows whose `payload.class` is in the
  set — an unclassified row is NOT claimable) and
  `SIBYL_AUTODEV_MAX_TASK_AGE_DAYS` (default 14; a row whose
  `payload.acked_at` — else `created_at` — is older is `stale_needs_ack`
  until `sibyl dispatch ack <id>`; that stamp is parsed by `safe_timestamptz`,
  also migration 067, so a hand-edited value reads as never-acked instead of
  raising inside the claim and halting every worker on the fleet). Skipped
  rows are summarised every pass by a read-only aggregate: **exact per-reason
  counts over the whole queued set, plus the 5 oldest `dispatch_id`s per
  reason** — bounded output, unbounded coverage, so a pilot row behind 200
  `ops` rows is still counted. `scripts/ops_tickets_to_dispatch.py` stamps
  `class=ops` on every row it routes, so the auto-filed channel is excluded
  from a pilot set by name, not by an absent key.
- **The flip channel is `deploy/env/dispatch-pilot.env`**, referenced by an
  `EnvironmentFile=` line placed AFTER `EnvironmentFile=/etc/sibyl/env` in
  BOTH driver units. `systemd.exec(5)`: *"Settings from these files override
  settings made with `Environment=`. If the same variable is set twice from
  these files, the files will be read in the order they are specified and the
  later setting will override the earlier setting."* `/etc/sibyl/env` already
  defines `SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL`, so an `Environment=` line
  for THAT key in the unit would be a silent no-op on gmk — only a later
  `EnvironmentFile=` wins. (Scoped to that key: `SIBYL_AUTODEV_PILOT_CLASSES`
  is new in this PR, so `/etc/sibyl/env` cannot define it and an
  `Environment=` line WOULD have worked for it — panel round 2, S6. The file
  carries both so the flip is one edit in one place.) The reference carries no leading `-`: a missing
  file must fail the unit, because a silently-skipped file leaves
  `SIBYL_AUTODEV_PILOT_CLASSES` UNSET, which is the filter OFF.
- **The pilot ships PAUSED.** `SIBYL_AUTODEV_PILOT_CLASSES=` (present but
  empty) is the filter ON with an empty set: nothing claims. Shipping the
  active `docs,tests,lint` set would make every pre-existing queued row of
  those classes claimable the moment the always-on listener restarts, and a
  `git pull` is not a decision. To start the pilot: edit
  `deploy/env/dispatch-pilot.env` (or a drop-in `EnvironmentFile=` read after
  it), set `SIBYL_AUTODEV_PILOT_CLASSES=docs,tests,lint`, then
  `systemctl --user restart sibyl-dispatch-listener`.
- **Daily batch, not piecemeal taps** —
  `SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL=0` (from that env file) means no
  per-PR Telegram nudge; PRs accumulate on GitHub and the operator reviews
  from `sibyl dispatch batch-report`. No timer ships with the pilot; to get
  the batch at 09:00 ET add a user-scope oneshot pair mirroring
  `sibyl-dispatch-draft-sweep.{service,timer}` with
  `ExecStart=/home/sibyl/sibyl/.venv/bin/sibyl dispatch batch-report --post`
  and `OnCalendar=*-*-* 13:00 UTC` (14:00 UTC once EST returns).
- **A batch row can only read `merge` if a PANEL RECORD vouches for its
  head.** There are exactly two ways one appears; with neither, every row
  holds on `panel:absent` — which is the expected steady state until you pick
  one:
  1. set `SIBYL_AUTODEV_PR_REVIEW=1` so `worker._maybe_review_pr` runs the
     in-loop review and leaves its `<!-- review: … -->` marker (default OFF,
     so this does not happen on its own); **or**
  2. a human posts, on its own line in a PR comment,
     `PANEL-VERDICT: MERGEABLE head=<full 40-char sha>`.

  Either way the comment's author must be in `SIBYL_PANEL_AUTHORS`
  (comma list, case insensitive; unset ⇒ the authenticated `gh` account). An
  unresolvable allowlist trusts nobody and everything holds; a record written
  by anyone else reads `untrusted_author`, not `absent`. This is the SAME
  variable the merge predicate reads (`docs/CI_GATES.md`), parsed the same
  way — set it once and both readers agree.
- **One panel round with the oracle dump** — that is `SIBYL_AUTODEV_PR_REVIEW=1`
  (`worker._maybe_review_pr`) plus the `state_brief` argument being added to
  the panel bridge on branch `claude/doctor-state-2026-09-09`; the pilot does
  not wire `state_brief` itself.

## Environment knobs

### Worker / dispatch (`worker.py`, `scripts/dispatch_worker.py`)

| Var | Default | Effect |
|-----|---------|--------|
| `SIBYL_DISPATCH_WORKER` | `0` | Must be `1` to enable the worker (or pass `--force`); guards against a stray `daemon-reload`. |
| `SIBYL_AUTODEV_PILOT_CLASSES` | unset | Pilot claim filter (`queue.claim_next`). Unset = off. Set = comma list of claimable `payload.class` values; rows without a class are not claimable; set-but-empty = PAUSE (nothing claims). Both driver units read it from `deploy/env/dispatch-pilot.env`, which **ships empty** — set it to `docs,tests,lint` there to start the pilot. |
| `SIBYL_AUTODEV_MAX_TASK_AGE_DAYS` | `14` | Rows not acknowledged (`payload.acked_at`, else `created_at`) within this many days are skipped `stale_needs_ack` until `sibyl dispatch ack <id>`. `0`/negative disables; a malformed value — `nan` and `inf` included — falls back to the default. Applies whether or not the class filter is on. |
| `SIBYL_PANEL_AUTHORS` | the authenticated `gh` account | Comma list (case insensitive) of logins whose panel record `batch-report` will trust. Unresolvable ⇒ empty ⇒ nothing is trusted and every row holds. The merge predicate (`scripts/_claude_action_predicates.py`, `docs/CI_GATES.md`) reads the same variable and parses it the same way; there it ships UNSET and unset refuses every record. |
| `SIBYL_AUTODEV_MAX_ITERS` | `4` | Iterate-to-green fix-up turns before handing off a `[needs-human]` draft PR. |
| `SIBYL_AUTODEV_AUTOMERGE` | `0` | `1` enables conditional *silent* auto-merge (safe-path + green CI). The supervisor exports `1`; the gmk oneshot worker leaves it off. |
| `SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL` | `1` | `0` makes autodev purely PR-opening: the PR opens and waits on GitHub as the review queue, but no `PR` chat-action / Telegram tap-to-approve nudge is emitted (nothing prompts a one-tap `chatops resolve --confirm` merge). PRs accumulate for batch review. Use during a release freeze. Independent of `AUTOMERGE`. |
| `SIBYL_AUTODEV_PR_APPROVAL_EXPIRY_S` | `86400` | How long a Telegram PR-approval request stays actionable (24h). |
| `SIBYL_AUTODEV_PR_REVIEW` | `0` | `1` posts an automatic expert-panel review as a PR comment before a human looks at it (step 5b, `pr_review.py`). Ships dark; the PR #1738 precondition for re-expanding the automerge allowlist. Fully advisory — never a merge gate, never fails the task. |
| `SIBYL_AUTODEV_PR_REVIEW_MAX_LINES` | `2000` | Skip the pre-review when the branch diff exceeds this many lines (cost cap). The skip is logged with its reason. |
| `SIBYL_DISPATCH_TIMEOUT_S` | `1800` | Timeout for a single `just pre-push` gate run. |
| `SIBYL_DISPATCH_CLAUDE_BIN` | `claude` | `claude` binary used by the worker's binary preflight. |
| `SIBYL_DISPATCH_GH_BIN` | `gh` | `gh` binary for PR create/merge. |

### Idle reconcile (`reconcile.py`)

| Var | Default | Effect |
|-----|---------|--------|
| `SIBYL_AUTODEV_RECONCILE` | `1` | `0` disables the idle PR-reconcile pass entirely. Its only *actions* are CI reruns (no capital, no merge) and — gated *additionally* by `SIBYL_AUTODEV_AUTOMERGE` — squash-merges of already-green safe-path PRs. |
| `SIBYL_AUTODEV_RECONCILE_WINDOW_H` | `72` | Only reconcile PRs from tasks created within this window; an older PR still red is treated as stuck/abandoned, not a flake to keep re-running. |
| `SIBYL_AUTODEV_RECONCILE_MAX_PRS` | `15` | Cap on PRs inspected per idle tick (the ~2-min cadence revisits the rest). |

### Resilient claude runner (`claude_resilient.py`)

| Var | Default | Effect |
|-----|---------|--------|
| `SIBYL_AUTODEV_MAX_WAIT_S` | `28800` (8h) | Cumulative-sleep budget before giving up with `rate_limited_gaveup`. |
| `SIBYL_AUTODEV_TURN_TIMEOUT_S` | `1800` | Per-turn timeout for one `claude -p` invocation (treated as transient → one retry). |

### Supervisor (`scripts/auto_dev_supervisor.sh`)

| Var | Default | Effect |
|-----|---------|--------|
| `SIBYL_AUTODEV_CONCURRENCY` | `3` | Parallel workers per drain pass. |
| `SIBYL_AUTODEV_HOURS` | `08-18` | Active window (24h, `HH-HH`). |
| `SIBYL_AUTODEV_DAYS` | `1-5` | Active ISO weekdays (`a-b`, 1=Mon). |
| `SIBYL_AUTODEV_IDLE_SLEEP_S` | `600` | Sleep between passes / when parked. |
| `SIBYL_AUTODEV_REPO` | this worktree's root | Repo root the supervisor operates on. |

Kill switch: `touch ~/.claude/AUTODEV_DISABLE` parks the supervisor loop
until removed. `UV_FROZEN=1` is exported for the same lockfile reason as
the gate.

## Entry points

- **Feeder** — `scripts/todos_to_dispatch.py`: enqueues open `TODOS.md`
  items tagged with a trailing `(auto-dev)` marker. Idempotent (skips
  codes that already have a non-cancelled task); `--dry-run` to preview.
- **Worker** — `scripts/dispatch_worker.py`: oneshot CLI/systemd wrapper
  around `worker.run_once()`. Exit codes: `0` processed a task, `42` queue
  empty, `3` disabled. Flags: `--max-tasks`, `--dry-run`, `--force`.
- **Merged-plan seeder** — `sibyl dispatch seed --plan <path> --class
  <docs|tests|lint|code> [--dry-run] [--json]` (`plan_seed.py`); exit 2 on a
  dirty/untracked/off-path plan, or one whose blob `origin/main` does not
  carry (`git fetch origin main` after the merge, then seed).
- **Daily batch** — `sibyl dispatch batch-report [--since-hours 24] [--json]
  [--post]` (`batch_report.py`); exit 1 if `gh pr list` failed or a `--post`
  was not confirmed. **Never merges.**
- **Re-acknowledge** — `sibyl dispatch ack <id>` stamps `payload.acked_at`
  so a `stale_needs_ack` row is claimable again; exit 1 if no non-terminal
  row has that id.
- **Supervisor** — `scripts/auto_dev_supervisor.sh`: the Mac driver that
  tops up the queue from TODOS.md and runs concurrent worker passes inside
  an active window. Wrap in `caffeinate -i` so display-sleep doesn't pause it.

## Database

Table `dispatch_tasks` (migration 019). Indexes: `idx_dispatch_tasks_claim`
(partial on `status='queued'`, the claim hot path), `..._parent`
(dispatcher lookup), `..._recent` (dashboard scan). The
`trg_dispatch_tasks_notify` AFTER INSERT/UPDATE trigger fires
`pg_notify('dispatch_tasks_changed', …)` with `{op, dispatch_id, status,
parent_session, worker_session}` — consumed by `DispatchTasksListener`.
</content>
</invoke>
