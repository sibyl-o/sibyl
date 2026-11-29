# Monitoring / ops-dashboard — operative knobs

Loads when working under `src/sibyl/monitoring/`. Full 2026-05-24 audit-closeout
narrative (6 changes + new endpoints/pages + WAD footers) is in
`docs/SESSION_LOG.md`. Still-operative knobs:

- **`STALE_GRACE_FACTOR = 1.5`** (`ops_dashboard.py`) keeps daily-cadence
  sources `warn` (amber) in the 24h-36h band instead of `stale` (red) at the
  cadence boundary.
- **`TradeApprovalGate` modes** (`off`/`observe`/`live`) in
  `LiveTrader._trade_approval_check`; `sibyl-paper-crypto.service` is pinned to
  `observe` (ADR-005 PROMOTE asymmetry: paper→shadow autonomous, shadow→live
  gated).
- **Endpoints** (all `portal_routes.py`):
  `/api/portal/{futures,dx-live,festina/ocaml-outputs,rolling-ic,calendar/24h,lessons/embeddings_status,deep-hedger}`.
  Page `/portal/futures` (nav `g u`).
- **RSI page** (`portal_routes_rsi.py`): `/api/portal/rsi/weather`, page `rsi` (nav `g n`; Promotion
  moved to `g j`, because `g g` can never fire). Reads the gate's own judgement only (`paired_streak`'s
  `judged`, the PG `family_run` archive): never recompute a crit, bound or streak in the route.
  The freeze fails closed (round running or clock unknown: serve the last stable snapshot, never
  compute); keep its own timer with the in-flight/generation/abort guards (`App.poll` does not exist).
  No halt or clear control on the RSI page (a weather book resets through #2501's gated path);
  every section reads read-only (PG via `_read_only`, never `check_r3.check`/`gather()` in-process).
- **Open incidents** (`portal_routes_incidents.py`): `/api/portal/incidents/open`, the incidents
  table (the system of record) for Live and Tomorrow. Kill-switch halts are halts, never "incidents".
  An unreadable table is `{error}`, never zero: Live's hero is TRADING CLEAN and Tomorrow says
  "unblocked" only when it was read with 0 critical. Live triages failed units by `kind`
  (`FailedUnit`: systemd `Type=oneshot` is batch; anything else, a `systemd-run` transient
  daemon included, is a service), never by a name regex. `/api/portal/halts/active` fails
  closed (`available: false`, an error, `count` null), never `{halts: [], count: 0}`; so does
  `/api/portal/units/failed` (`decision_support.scan_failed_units()` records the scopes it could
  not list), and a failed unit's time is read in the zone systemd prints (INC-2).
  C4 and halts/active read `read_paper_states(missing=True)` (#2583; the default reader every
  other consumer reads is unchanged). There, a book that requires a checkpoint
  (`Book.requires_checkpoint`) and has none on disk is a named `state_missing` row, and a
  required book with no row at all is unread. halts/active names a `state_missing` book even
  when its own latch read halted, and still lists the halt (#2607).
  Live and Tomorrow render under a per-poll generation AND a per-visit token (the router runs
  a page script afresh on every visit; teardown retires the visit): a late read never repaints
  a newer one or the next visit. Live's composite keeps its health only if no newer health read
  started while it was in flight. The WS topbar push sends `halt_count: null` on a failed read.
- **Boot-composite endpoints** (mirror `/api/portal/tomorrow`; #1062):
  `/api/portal/{live,festina,chatops/overview}` fan each page's per-page boot
  XHR (was 13-14 cold fetches) into ONE in-process response with per-section
  `try/except → {error}` soft-fail. Client `bootComposite()` + per-section
  fallback to the individual `loadXxx()` loaders (KEPT for the 30s poll + WS).
  7 `live` routes factored to behavior-preserving module-level `_read_*`
  helpers (original route → one-line caller).
  **A new portal route MUST be added to `docs/api/portal_openapi.yaml`** or the
  lint OpenAPI-drift + `check_panes_against_routes.py` gates go red.
- **`DEAD_PRODUCER_WINDOW_BDAYS = 5`** (`measurement_health.py`) **must equal
  `_DEAD_PRODUCER_BDAYS`** (`incident_digest.py`). The 9am digest's dead-producer
  clock and the measurement-health liveness panel judge the SAME producers on the
  SAME signal, so two hand-maintained windows for one signal is a drift bug. It is
  pinned by TEST, not by import — `incident_digest` pulls `sibyl.db` at module
  scope and a DB import must never become a dependency of a health module (which
  is also why `_minus_business_days` is duplicated). Change one, change both.
- **Producer liveness never returns `fail`, and never returns `[]`.** `warn` is the
  strongest verdict, because a reboot mimics producer death — so a human rules.
  (`measurement_health.py`'s docstrings also justify this by "§8 termination is
  irreversible"; the 2026-08-17 retraction established that no such termination
  path exists in the frozen protocol, so cite the reboot ambiguity, not §8 — and
  do not re-propagate the phrase.) An empty list would let the panel go green
  while attesting a liveness it never measured, so "no producers found" is an
  `info` row instead — the same reason a raise inside `collect_producer_liveness`
  is replaced with an explicit un-attested row rather than dropped.
- **`assess_dx_paper` has three outcomes, not two.** `restarted=True` means
  UNMEASURABLE (counters went backwards ⇒ the deltas span two engine lifetimes) —
  it is NOT a pass and NOT a recovery, so the CLI's cooldown stamp must not be
  cleared on it, and the idle streak is HELD across the bounce rather than zeroed
  or incremented.
- **`architect`→`synthesis` page rename** (#1062 slug + #1068 file): the page
  slug, nav (`g x`), and file are all `synthesis` (`pages/synthesis.html`); the
  dead `/api/architect/*` backend remains unused. Renaming a page slug means
  updating file-stem tooling too (the hourly `dashboard_visual_audit.py` globs
  page file stems).
- **One "CI on main" classifier (C1, #2514).** `_classify_cicd_run` (`portal_routes.py`)
  tags every run in `/api/portal/cicd` `{is_ci_main, is_dispatcher, scheduled, skipped}`,
  and `_compute_ci_main_verdict` decides "is main green?" ONCE, as `ci_main`.
  `is_ci_main` = a `CI_MAIN_WORKFLOWS` run (`CI`, `Test`: pinned by test to
  `ci-fail-dispatch.yml`'s `workflow_run` list) on `main` with `event == "push"`, a
  positive allowlist (a `pull_request`, `schedule` or `workflow_dispatch` run, which can
  run at an old ref, never decides); `is_dispatcher` = `event == "workflow_run"` (not a
  name list); `scheduled` = `event == "schedule"`. Verdict, first match wins: unknown if
  gh failed; red if either workflow's newest decisive run failed; running if either has
  a newer run in flight; unknown if either has no decisive main run in the window (its
  `as_of` and `reason` still name the build that is present); green only if both
  passed. Cancelled and skipped runs decide nothing. The /cicd hero and the topbar dot
  both render it through `ciMainView` in `portal.js`, so they cannot disagree on the
  state or its colour (the hero alone adds the fails, queue and pool tints); never
  re-derive it from `recent_runs` on the client. Sparklines colour only a success ok,
  heatmap buckets count skipped runs apart (`skipped`, not activity), and the offenders
  and recent-runs table filter on `is_dispatcher`. The rollups (heatmap, fails split,
  `fail_24h`, offenders) count the verdict's failing set `_CICD_FAIL`, and the heatmap
  its in-flight set (the heatmap still counts `cancelled` as fail: a follow-up).
- **The three irreversible buttons are gated (PR-S, 2026-10-09; critic M5/M6).** Each
  refusal is a 409 with the reason, and every gate fails CLOSED.
  - `POST /api/portal/clear-killswitch` refuses the weather books
    (`strategy_kill_switch.WEATHER_BOOKS`, pinned by test to `check_r3.BOOKS` and to the
    configs' checkpoints) in any spelling, and any name containing "weather". The
    refusal lives in `clear_halt` itself (raises `WeatherClearRefused`, no override), so
    every clear path refuses: the dashboard (asks first, so it spends no rate limit),
    MCP (through the dashboard), Slack `/sibyl resume`, `sibyl kill-switches clear`, and
    the halt scrubber (`scripts/clear_stale_halts.py`, which skips the book). A daily
    drawdown / daily-loss trip resets through #2501's
    `scripts/paper_killswitch_daily_reset.py`, which keeps every other trip for an
    operator and never reads a `.halted` file; the rest is an operator decision.
  - A **ruin** latch (equity at or below `(1 - max_ruin_loss_pct)` of the book's `[risk]`
    bankroll, paper-book correctness 2026-11-28) is refused the same way: `clear_halt`
    raises `RuinClearRefused` unless `acknowledge_ruin` is set, and only the CLI sets it
    (`sibyl kill-switches clear <book> --ruin`). The dashboard asks `ruin_clear_refusal`
    BEFORE its cooldown (a refused clear spends no rate limit) and answers 409; Slack and
    the halt scrubber refuse too. A ruin clear only re-arms the latch: the book's next
    boot re-checks its equity and trips again unless it is back above the floor.
  - **Quiet windows are checked at the spawn, with look-ahead** (round 1): on entry
    AND again immediately before safe-merge / `gh run rerun` is spawned, refusing too
    when `now + worst case` (merge 90 s `MERGE_WORST_CASE`, rerun 30 s
    `_RERUN_WORST_CASE`) reaches a window, so no action straddles an opening.
  - `POST /api/portal/prs/{n}/merge` refuses inside the quiet windows
    (`merge_windows.py`: 12:30–17:00Z daily; Sun 20:00 – Mon 04:30 America/New_York,
    wall clock), on a head that is not a full 40-hex sha (never `--match-head-commit ""`),
    within `_MERGE_COOLDOWN_S` (30 s, 429) of the button's last attempt (a gate refusal
    spends none), and without a `PANEL-VERDICT: MERGEABLE` for the current head, judged by
    the merge predicate's own `panel_verdict_for_head`. **`SIBYL_PANEL_AUTHORS` must be
    in `/etc/sibyl/env`** (the dashboard unit's `EnvironmentFile`, and the ChatOps
    consumer's cron line sources it; the `.claude/settings.local.json` route in
    `docs/CI_GATES.md` is for Claude sessions and reaches neither), then a
    `sibyl-dashboard` restart; unset, every merge is refused. It then merges only
    through `scripts/safe-merge.sh <n> -- --match-head-commit <head> --delete-branch
    --repo sibyl-o/sibyl` (an explicit `--repo` keeps `gh pr merge` from deleting a local
    branch in, or switching and pulling, the production checkout). All of it is
    `gated_merge` in `merge_gate.py`, which the ChatOps-confirmed merge
    (`dispatch/pr_merge_consumer.py`) also calls: a refusal there is the action's
    recorded error, and it no longer runs `gh pr update-branch` (that pushes a head no
    verdict names). The worker's safe-path automerge (`dispatch/automerge.py`) is a
    separate, ungated path.
  - `POST /api/portal/cicd/run/{id}/rerun-failed` refuses inside the quiet windows,
    while any run is not yet completed (one `gh run list --status` query per busy state,
    plus the newest 50 runs where any status but `completed` counts), and for
    `_RERUN_HOLD_S` (120 s) after a re-run was attempted — one CI run at a time on the
    shared runners. The hold (and the merge cooldown) is `action_hold.py`: a file under
    `<data>/dashboard_holds/` read and claimed under an exclusive `fcntl` lock, so it
    binds every process and worker (gmk's ExecStart has no `--workers` today, observed
    2026-10-09). Once `gh run rerun` is spawned, every outcome (success, timeout,
    cancellation, a transport failure, a gh error) keeps the hold, measured from the
    spawn; only a refusal before the spawn or a spawn that failed to start releases it.
- **The /prs fleet model is server-side (DB-16 PRS, 2026-10-09).** `_load_prs_payload`
  reads `gh pr list` and main's required checks at once
  (`.../branches/main/protection/required_status_checks`, `_REQUIRED_CHECKS_CACHE`,
  30 min; a failed read is never cached), then a GraphQL `commits(last:1)` head-commit
  query naming exactly the listed PRs (`prN:pullRequest(number:N)`: an unordered
  `pullRequests(first:100)` returns the OLDEST 100, `gh pr list` the newest; and
  `gh pr list --json commits` exceeds GitHub's 500k-node cap at `--limit 100`).
  **Mergeable** (`mergeable_now`) follows mergeStateStatus on a non-draft: CLEAN,
  UNSTABLE, HAS_HOOKS, and BEHIND when the base's `strict` is false. Never gh's
  conflict-free `mergeable` (10-09: 11 "mergeable", 4 CLEAN, 7 BLOCKED by missing
  required checks). Drafts are never mergeable, blocked or conflicting.
  `summary.verdict` is BREACH only for a NON-DRAFT conflict or red CI (ACTION_REQUIRED,
  STALE and STARTUP_FAILURE are red), and `prs.html` renders it without re-deriving it.
  A PR's `ci_status` is green only when every required check is present and passing
  (`incomplete` otherwise; `unverified` when the required set can't be read, so it is
  never a false ✓). Main's checks apply to PRs into main only (10-09: main was the only
  protected branch, 0 rulesets). **Stale** = the newer of the head commit's
  committedDate and `createdAt` is >3 d old; never `updatedAt`, because a bulk label
  touch moves it; no head date means unknown, never stale. `_PRS_CACHE` is a
  `SingleFlightTTL` (60 s), so concurrent cold requests share ONE fetch. Pinned by
  `tests/unit/monitoring/test_portal_prs_fleet.py`, including static checks over
  `prs.html`.
- **`SingleFlightTTL` runs each load as its own task** (`cache_helpers.py`, DB-16 PRS
  fold). Every requester awaits it through `asyncio.shield`, so one cancelled request
  (a client disconnect), the starter included, never cancels the shared fetch; a load
  whose requesters all left still caches. A failed load's exception is marked
  retrieved (no "never retrieved" log).

## Incident management (`incident_*.py`, 15 modules)

Moved here from the root Module Map (#1555): it is monitoring-scoped, and a
15-module description does not need to sit in the always-loaded root file.

**Incident management** (P0→P1c.1: PRs #1467/#1474/#1475/#1478/#1528/#1544/#1550/#1555; migrations 056-059). PG is the system-of-record; GitHub Issues + Slack are *projections*. `incident_ingress.py` = the single chokepoint for BOTH alert stacks (AlertManager + WebhookNotifier): severity gate → **event-type allowlist** (`incident_policy.INCIDENT_EVENT_TYPES`; `risk_breach` denied as a routine risk-gate outcome, unknown types **fail OPEN** because AlertManager uses free-text titles as `event_type`) → inhibition → upsert, then transition-gated projection (a recurrence projects only on a severity escalation). `incident_signature.py` = the dedup key: volatile tokens redacted, Kalshi contract slugs collapsed to `<contract>`, and **set membership moved out of the key entirely** for the four families that enumerate their members — two unit-liveness shapes, the paper-ledger fold mismatch, the frozen-book dormancy alert — via one dispatch table (`canonical_membership_free`), so a book/unit joining a failing set no longer mints a new incident. `incident_store.py` = PG CRUD (partial unique index ⇒ at most one ACTIVE incident per signature; `close_reason` ∈ auto_resolved/operator_resolved/superseded/**ttl_expired**). `incident_reconcile.py` = the sweeps driven by `scripts/incident_sweep.py` (`sibyl-incident-sweep.timer`, 10 min): recovery-close → **TTL close** (spec §7.6 fallback for types with no recovery pair; recovery-paired types excluded so quiet ≠ recovered) → **supersede** (a liveness set strictly contained in a *newer* one of the same family) → PG↔GitHub reconcile (issue creation is sweep-only and capped). **Every close lands in PG first** and the GitHub close follows; a failed one is logged, counted, and re-closed by reconcile phase (c), so a GitHub outage (2026-11: a rejected `SIBYL_INCIDENTS_GH_TOKEN`) never holds an incident open. Because that makes a broken projection otherwise silent, a sweep with any failed GitHub close records a WARNING `incident_projection_failed` straight into the ingress, and a sweep whose closes all succeed sends its recovery (`incident_projection_recovered`, a full-clear pair); the oneshot still exits 0, never a failed unit. A producer whose page and record differ uses `incident_delivery.notifier_without_incident_hook` + `record_incident` (the unit-liveness sweeper: recorded at the finding severity every sweep, reminded in Slack at warning). Plus `incident_github.py` / `incident_projector_{github,dryrun,composite}.py`, `incident_slack{,_actions}.py`, `incident_digest.py` (9am-ET rollup + the #1620 ADR-026 release-clock watchdog — six accrual clocks; when populated the digest always posts, so empty-day suppression covers only the incident half), `incident_redact.py`, `incident_hook.py`, and `incident_delivery.py` (#2427's lessons, first user `autopilot/single_look_canary.py`): `deliver` sends to Slack with the webhook stack's incident hook disabled and drives the ingress itself, reporting each side, because `WebhookNotifier.notify_sync` returns `True` without calling its hook when no Slack channel applies and swallows the hook's exceptions; `latest_incident` reads the store (`IncidentStore.latest_incidents`: the latest row per domain, in any state) so a producer decides from the store, never from a local memory of what it sent. Flags: `SIBYL_INCIDENTS_{ENABLED,GITHUB,SLACK,GH_TOKEN,TTL_S,STABILITY_S}`, plus `SIBYL_RELEASE_LOOK_DEFECT_PRS` (ops-settable look-defect PR list — fill it in without a code change). Detail: `docs/KEY_CLASSES.md`.

## See also

- `src/sibyl/monitoring/README.md` — component table and architecture
- Root `CLAUDE.md` → "Local Development Services" for restarting the dashboard
