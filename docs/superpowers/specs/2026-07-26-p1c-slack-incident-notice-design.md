# Spec: P1c — Slack Incident Notice + Actions

**Date:** 2026-07-26
**Status:** Draft (design; pending panel + operator review)
**Parent arc:** `2026-07-24-slack-github-incident-triage-design.md` — Decision D2 (Slack split by determinism)
**Builds on:** P0 (#1467), P1a (#1474), P1b (#1475), the ingress-vs-sweep concurrency fix (#1478) — all merged to `main` and live in production (`SIBYL_INCIDENTS_ENABLED=1`, `SIBYL_INCIDENTS_GITHUB=1`).

---

## 1. Context

The incident system now records real incidents in PG and projects them to real GitHub Issues. What it can't do yet: tell a human in real time, or let them act on it without leaving Slack. This is the first of D2's three Slack pieces to get built (approvals/buttons — the other two, a conversational advisor and digests, are OpenClaw-owned and out of scope here).

**This is not a greenfield build.** The repo already has substantial, currently-dormant Slack infrastructure:
- `src/sibyl/monitoring/slack_app.py` — a complete `slack_bolt` Socket Mode app (`/sibyl status|halt|resume|approve|reject|dashboard|ask`, Block Kit modals, its own systemd unit `deploy/systemd/sibyl-slack-app.service`), operating on `strategy_kill_switch`/`RecommendationQueue` — has nothing to do with incidents or `chat_ops`. **Not currently running** on gmk (service disabled; zero `SLACK_*` env vars configured).
- `WebhookNotifier._send_to_channel` (`webhooks.py`) — already posts severity-routed `chat.postMessage` (critical→pages+mention, warning→ops, info→digest) for any event through `notify()`, unconditional on `SLACK_BOT_TOKEN`/`SLACK_CHANNEL_*` being set. Since P1a wired ~34 webhook call sites to also feed the incident system, this means plain-text (non-incident-aware — no GitHub link, no occurrence count, no D4 state) alerts would already appear in Slack the moment credentials exist. This spec supersedes that generic path for incident-originated events with a purpose-built, richer notice (§5.1) — the generic webhook path is untouched for non-incident alerts.
- `src/sibyl/chat_ops/` — an 8-kind `ChatActions` PG-queue + LISTEN/NOTIFY + portal UI, historically fed by a now-disabled Telegram poller (superseded by OpenClaw owning the bot's `getUpdates`). Not reused here — incident actions need their own small, focused mutation functions (§5.3), not a generic approval-queue abstraction.
- `incidents.muted_until TIMESTAMPTZ` (migration 056, P0) — a column that has existed since the very first incident migration with **zero consumers anywhere in the codebase** (confirmed via full-tree grep). This spec is what finally gives it a reader and a writer.

## 2. Goals / Non-goals

**Goals**
- Post a rich, incident-aware Slack notice (severity, domain, occurrence count, GitHub issue link or "pending", D4 reopened-state) on `open`/`recurrence`, immediately (no 10-minute sweep delay — unlike GitHub-issue creation, a duplicate Slack post is cosmetic noise, not a data-integrity problem, so this can safely stay on the fast live alert-dispatch path).
- Four actionable buttons on that notice: **Acknowledge**, **Snooze** (duration picker), **Resolved**, **Pin for follow-up**.
- Reuse existing mechanisms wherever one already exists — `mark_operator_resolved()` + `GitHubClient.close()` for Resolved; the dormant `muted_until` column for Acknowledge/Snooze; a new GitHub label (mirroring P1b's `incident`/`sev/*`/`domain/*` labels) for Pin, not new PG state.
- Extend the *existing* `slack_app.py` Socket Mode process for button handling rather than standing up a second Bolt app (avoids a second WebSocket connection, a second systemd unit, and duplicated env-var/token plumbing).
- Zero changes to `IncidentIngress`, `GitHubProjector`, or `ensure_issue` (all already shipped and panel-reviewed) — the notice-posting projector is added *alongside* `GitHubProjector` via a new tiny fan-out wrapper, not by modifying either.

**Non-goals**
- The conversational Slack advisor and digest cron (D2's other two pieces) — OpenClaw-owned, separate work.
- Editing/updating a *previously posted* notice from a process other than the one handling the button click (e.g., the sweep auto-resolving an incident later cannot retroactively edit an old Slack message). Slack's per-interaction `response_url` (used for button-triggered `replace_original=True` edits) is only valid for a bounded window and only reachable from the interaction handler itself — building a durable "edit this specific message later" capability would require storing `channel`+`ts` per incident, which this spec deliberately avoids (YAGNI — see §7 for the rejected alternative).
- A generic `ChatActions`-based approval abstraction — incident actions get their own small, direct mutation functions instead (§5.3), since none of the four actions need the generic queue's pending/confirmed/denied/expired lifecycle.
- Ranking/prioritizing which incidents are "worth" a Slack notice vs. GitHub-only — every `open`/`recurrence` gets a notice unless muted (see `muted_until` semantics, §5.2), matching the existing GitHub projection's blanket coverage.

## 3. Decisions

| # | Decision |
|---|---|
| A | New module `src/sibyl/monitoring/incident_slack.py`: `SlackClient` (thin `chat.postMessage` wrapper, mirrors `GitHubClient`'s shape — `from_env()`, injectable runner for tests) + `SlackProjector` (implements the same `.project(action: dict) -> None` interface as `DryRunProjector`/`GitHubProjector`). |
| B | New tiny module `src/sibyl/monitoring/incident_projector_composite.py`: `CompositeProjector` fans `.project(action)` out to a list of projectors, in list order, each independently fail-soft (one raising doesn't stop the others). `incident_hook.py`'s `_select_projector` is extended to build `CompositeProjector([GitHubProjector(...), SlackProjector(...)])` — **`GitHubProjector` always listed first** — when both are configured, or either alone, or neither (falls back to `DryRunProjector`); no change to `IncidentIngress` itself. |
| C | **Acknowledge** and **Snooze** both write `incidents.muted_until` (Acknowledge = `now() + 1 hour` fixed; Snooze = an explicit duration the operator picks: 4h / 24h / until tomorrow 09:00 **server-local time**, i.e. gmk's system timezone (confirmed US/Eastern from observed `EDT` timestamps) — no new timezone dependency or per-operator preference, matching every other `now()`-based timestamp already used throughout `incident_store.py`). `SlackProjector` checks `muted_until` before posting a `recurrence` notice — if still in the future, skip silently (PG/GitHub recording is completely unaffected; only the Slack *notice* is suppressed). `open` notices are never suppressed (a brand-new incident can't already be muted). |
| D | **Resolved** button calls `store.mark_operator_resolved(incident_id)` then, if `gh_issue_number` is set, `client.close(number, f"Resolved via Slack by <@{actor}>")` — the exact same store/client methods P1b already built for the reconcile-detected operator-close path, just invoked synchronously and immediately from the button instead of waiting for the sweep to notice a GitHub-side close. |
| E | **Pin for follow-up** adds a `follow-up` GitHub label to the incident's issue via a new `GitHubClient.add_label(number, label)` method (mirrors `create_issue`'s `gh issue edit <n> --add-label <label>` shape). The `follow-up` label must exist on the repo before use (operator/deploy step, matching how `incident`/`sev/*`/`domain/*` were pre-created for P1b) — `gh` validates label existence client-side and errors otherwise. No PG state. |
| F | Button handling extends `slack_app.py` (not a new Bolt app): a new regex `INCIDENT_ACTION_RE` + one `@bolt.action(INCIDENT_ACTION_RE)` handler, mirroring the existing `REC_ACTION_RE`/`rec_decision` pattern exactly (`action.get("value")` carries the incident id, `respond(..., replace_original=True)` edits the notice in place to show the action taken — no new PG columns needed for this, since Bolt's per-interaction `response_url` handles it). The actual mutation logic lives in a new, independently testable module `src/sibyl/monitoring/incident_slack_actions.py` (mirrors how `resolve_recommendation` is separate from its Bolt wiring) — kept separate from `incident_slack.py` because it runs in a different process (only `slack_app.py` imports it; `incident_slack.py`'s `SlackProjector` is imported by every alert-emitting daemon). |
| G | New flag `SIBYL_INCIDENTS_SLACK` (mirrors `SIBYL_INCIDENTS_GITHUB`'s pattern exactly) — independently gates whether `SlackProjector` is wired into the composite. Reuses the existing `SLACK_BOT_TOKEN` (already used by `slack_app.py`/`webhooks.py` — same bot, one token). New env var `SLACK_CHANNEL_INCIDENTS` (required, no fallback to `PAGES`/`OPS`/`DIGEST` — incident notices get their own channel so they don't blend with unrelated alert traffic; missing → fail-soft to no-op with a logged warning, same pattern as a missing GH token). |

## 4. Architecture

```
Live alert path (unchanged: IncidentIngress → CompositeProjector.project(action))
                                                    │
                        ┌───────────────────────────┼───────────────────────────┐
                        ▼                           ▼                           
                 GitHubProjector              SlackProjector (NEW)
                 (unchanged, P1b)              - checks muted_until on recurrence
                                                - posts chat.postMessage with
                                                  Block Kit buttons on open/recurrence
                                                - reads store.get(id) for gh_issue_number
                                                  (renders link or "pending")

Sweep (unchanged, run_reconcile — sole GitHub-issue creator, #1478)

Slack button click (slack_app.py, Socket Mode, separate process)
    @bolt.action(INCIDENT_ACTION_RE)
        → incident_slack_actions.handle_incident_action(action_id, incident_id, actor)
            "ack"            → store.set_muted_until(id, now()+1h)
            "snooze_4h"       → store.set_muted_until(id, now()+4h)
            "snooze_24h"      → store.set_muted_until(id, now()+24h)
            "snooze_tomorrow" → store.set_muted_until(id, tomorrow 09:00 local)
            "resolve"         → store.mark_operator_resolved(id); client.close(gh_number, ...)
            "pin"             → client.add_label(gh_number, "follow-up")
        → respond(text=<confirmation>, replace_original=True)
```

`CompositeProjector` is the only new thing `IncidentIngress` ever sees (via `_select_projector`); `IncidentIngress` itself is untouched.

## 5. Design

### 5.0 Why `GitHubProjector` must run before `SlackProjector` in the composite

Post-concurrency-fix (#1478), neither `open` nor `recurrence` creates a GitHub issue synchronously on the live path (`allow_create` defaults `False`) — so ordering never affects whether a *create* happens. It does affect **adopt**: `GitHubProjector`'s own `ensure_issue` call can adopt-by-marker (stamping `gh_issue_number` in PG) within the *same* event if the sweep created the ticket moments earlier. If `SlackProjector` ran first and read `store.get(incident_id)` before that adopt landed, its notice would show "pending" for a ticket that, microseconds later, actually exists — cosmetically stale, not a correctness bug (the *next* recurrence's notice would show it correctly), but free to avoid by fixing the list order so `GitHubProjector`'s adopt (if any) commits before `SlackProjector` reads the row.

### 5.1 `SlackProjector.project(action)` — message content and posting

Reads from the `action` dict (already carries `incident_id`, `occurrence_count` — same shape `GitHubProjector` already consumes, no ingress change needed) plus one `store.get(incident_id)` call for `severity`/`domain`/`signature_debug`/`gh_issue_number`/`state`. Redacts the same way `ensure_issue` does (reuses `sibyl.monitoring.incident_redact.redact` — no new redaction logic).

- `open` → always posts. Header: `[:rotating_light: critical]` or `[:warning: warning]` + redacted `signature_debug`. Body: domain, "GitHub ticket: pending (created within ~10 min)" if `gh_issue_number is None` else a real issue link. Buttons: Acknowledge | Snooze ▾ | Resolved | :pushpin: Pin for follow-up, each carrying `value=str(incident_id)`.
- `recurrence` → checks `store.get(incident_id)["muted_until"]` (new column added to `get()`'s SELECT, see §5.2) first; if in the future, return without posting (silent — PG/GitHub already recorded the recurrence via the existing, untouched paths). Otherwise posts an update: "recurred ×N" + current occurrence count + the same buttons (a *new* message, not an edit of the original — no durable message-ref state is kept, §2 non-goals).
- Anything else (`schedule_close`, unknown) → no-op, matching `GitHubProjector`'s own convention exactly.
- The whole `.project()` is wrapped in one outer `try/except Exception → log + return` (identical fail-soft shape to `GitHubProjector.project`) — a Slack posting failure must never break the alert-dispatch path or affect the sibling `GitHubProjector` in the composite.

### 5.2 `IncidentStore` additions (`incident_store.py`)

- `get()`'s SELECT gains `muted_until` (one added column; existing dict keys unchanged, so `ensure_issue`/`reconcile`'s existing consumption is unaffected — additive, not breaking).
- New: `set_muted_until(incident_id: int, until: datetime) -> None` — a single UPDATE, byte-for-byte mirroring `set_gh_issue_number`'s shape (`transaction()`, one UPDATE, no return value needed since it's fire-and-forget from a button handler that already has its own success/failure reporting via the Slack response).

### 5.3 `incident_slack_actions.py` (new, testable independent of Slack/Bolt)

```python
def handle_incident_action(action_id: str, incident_id: int, actor: str, *, store, gh_client) -> dict:
    """Pure-ish dispatcher: mutates PG/GitHub per action_id, returns a
    result dict for the Bolt wrapper to render. Mirrors resolve_recommendation's
    shape in slack_app.py. Never raises — catches its own errors and returns
    {"ok": False, "error": ...}."""
```

Handles `ack`, `snooze_4h`, `snooze_24h`, `snooze_tomorrow`, `resolve`, `pin` — each a small, direct branch (no dynamic dispatch table needed for six cases — YAGNI). `resolve` and `pin` need a `GitHubClient` (built via `GitHubClient.from_env()` once at `slack_app.py` module load, same lifecycle as `SlackClient`/other long-lived resources in that process); `ack`/`snooze_*` only need `store`.

### 5.4 `slack_app.py` changes (additive only)

- New `INCIDENT_ACTION_RE = re.compile(r"^incident_(ack|snooze_4h|snooze_24h|snooze_tomorrow|resolve|pin)$")`, placed next to the existing `REC_ACTION_RE`.
- One new `@bolt.action(INCIDENT_ACTION_RE)` handler in `_register_handlers`, structurally identical to `rec_decision` (ack → call `handle_incident_action` → `respond(text=..., replace_original=True)`).
- No changes to any existing handler, slash command, or the `/sibyl` command tree.

### 5.5 `GitHubClient.add_label()` (new method, `incident_github.py`)

```python
def add_label(self, number: int, label: str) -> None:
    """gh issue edit <n> --add-label <label>. Retried via the same
    _run_with_retry path as comment/close."""
```

**Verified against the real repo (2026-07-26):** `gh issue edit 1479 --add-label incident` on an issue that already carries that label returns `rc=0` — genuinely idempotent server-side, unlike `close`/`reopen` (which raise a non-zero exit on repeat and need the `_ALREADY_RE` short-circuit). `add_label` therefore needs **only** the plain retry path (`_run_with_retry`) — no `_ALREADY_RE`-style idempotency check, since there is no "already labeled" error case to special-case.

## 6. Testing

- `SlackProjector`: mock `SlackClient`, assert `open` always posts with the right blocks/buttons; `recurrence` skips when `muted_until` is in the future (mock `store.get` returning a future timestamp) and posts when not muted or `None`; whole-method fail-soft (a raising `SlackClient.post` doesn't propagate).
- `CompositeProjector`: two fake projectors, one raises on `.project()` — assert the other still gets called and the composite itself doesn't raise.
- `incident_slack_actions.handle_incident_action`: one test per action_id against fake `store`/`gh_client`, mirroring `test_incident_ensure.py`'s fake-based style — `ack`/`snooze_*` assert the right `set_muted_until` argument (exact timestamp math for each duration); `resolve` asserts both `mark_operator_resolved` and `client.close` are called, and that `close` is skipped when `gh_issue_number` is `None`; `pin` asserts `add_label(number, "follow-up")`.
- `slack_app.py`: one routing test for `INCIDENT_ACTION_RE` mirroring the existing `rec_decision` test's shape (patch `handle_incident_action`, assert it's called with the parsed action + value, assert `respond(replace_original=True)`).
- `GitHubClient.add_label`: argv shape (`gh issue edit <n> --add-label <label>`) + retry-on-transient (via `_run_with_retry`, same as `comment`) — no idempotency-check test needed (verified `rc=0` on a duplicate label, §5.5).
- `incident_store.get()`: extend the existing test to assert `muted_until` is present in the returned dict; `set_muted_until`: assert the UPDATE SQL + args.
- No real Slack API calls in any unit test (matches the existing `slack_app.py` test convention — mocked Bolt/`AsyncApp`).
- `just pre-push` green. No migration (column already exists).

## 7. Rejected alternatives

**Durable Slack message reference (store `channel`+`ts` per incident) to support editing a notice from a later, different event (e.g., the sweep auto-resolving an incident hours after the original notice).** Rejected for this phase: Slack's `response_url`-based `replace_original` already covers the actual use case (a human clicking a button on the notice they're looking at) with zero new state; a durable ref only matters for the sweep-initiated auto-close case, which is a nice-to-have (posting a *new* "auto-resolved" message is an acceptable, simpler substitute) not a requirement — revisit if operational experience shows the lack of an edited original is confusing.

**Reusing `chat_ops`'s `ChatActions` queue for incident actions.** Rejected: `ChatActions`' pending/confirmed/denied/expired/consumed lifecycle is built for approval-gated actions with an explicit resolution step (e.g., PROMOTE, TRADE) — none of the four incident actions need that lifecycle (they're direct, immediate mutations, not requests awaiting a separate confirm). Forcing them through `ChatActions` would mean a new `INCIDENT` kind plus a resolution path that doesn't map cleanly onto any of `ack`/`snooze`/`resolve`/`pin`'s actual semantics.

**A dynamic action-dispatch table (`dict[str, Callable]`) in `incident_slack_actions.py` instead of an explicit if/elif chain.** Rejected: six cases, unlikely to grow much (the four actions map onto a fixed set of duration/verb combinations) — a dispatch table adds indirection for no real benefit at this size (YAGNI).

## 8. Rollout

1. Merge (inert — `SIBYL_INCIDENTS_SLACK` unset in production).
2. Operator creates a Slack app in `teamsibyl.slack.com` if one doesn't already exist for this purpose (Socket Mode enabled, bot token + app-level token + signing secret), sets `SLACK_BOT_TOKEN`/`SLACK_APP_TOKEN`/`SLACK_SIGNING_SECRET`/`SLACK_CHANNEL_INCIDENTS` in `/etc/sibyl/env`.
3. Operator pre-creates the `follow-up` GitHub label on `sibyl-o/sibyl` (same one-time step as P1b's initial label set).
4. Operator enables + starts `sibyl-slack-app.service` (currently disabled; already exists).
5. Operator flips `SIBYL_INCIDENTS_SLACK=1`, restarts the alert-emitting daemons (same restart pattern used for `SIBYL_INCIDENTS_ENABLED`/`GITHUB`) so `_select_projector` picks up the composite.
6. Watch a real incident notice land in `#sibyl-tickets` (or whichever channel `SLACK_CHANNEL_INCIDENTS` points at) with working buttons before considering this done.

## 9. References

- Parent arc spec `2026-07-24-slack-github-incident-triage-design.md`, Decision D2.
- P1b spec `2026-07-25-incident-p1b-github-projection-design.md` (the `ensure_issue`/`GitHubProjector`/redaction conventions this spec reuses without modification).
- `src/sibyl/monitoring/slack_app.py` (existing Socket Mode app + `rec_approve`/`rec_reject` button pattern, extended not replaced).
