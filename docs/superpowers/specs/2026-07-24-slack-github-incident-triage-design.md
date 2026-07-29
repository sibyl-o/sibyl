# Spec: Slack + GitHub-Issues Incident Management & Claude Triage

**Date:** 2026-07-24
**Status:** Draft (design approved; pending spec review)
**Author:** operator + Claude (brainstorming session)
**Panel critique:** `docs/superpowers/specs/2026-07-24-panel-critique.md` (6/7 legs; folded in below)

---

## 1. Problem

Sibyl's operational alerts are delivered to Telegram and **go un-noticed / lost**. A Telegram (or Slack) message has no state: once it scrolls off, it is gone, so real incidents get missed. The operator wants alerts to become **persistent, trackable tickets** that drain to zero, with **Claude helping triage** (diagnose, propose fixes) — and wants the work to improve both the Slack setup and Sibyl itself.

## 2. Goals / Non-goals

**Goals**
- Every actionable/critical incident becomes a **persistent, deduped, auto-closing ticket** with a clear lifecycle.
- The operator is **notified where they act** and can **approve operational actions from Slack** (the current Telegram approval path is disabled-by-design).
- Claude provides **first-pass triage** (diagnosis + a draft fix) and **on-demand conversational follow-up**, safely (advise + draft only; no autonomous state changes).
- The alert pipeline **observes its own health** (who watches the watcher).
- Retire Telegram once Slack is proven — evidence-gated, not calendar-gated.

**Non-goals (this spec)**
- No autonomous execution of state-changing actions by any Claude (halt/clear/promote/merge stay human).
- No public HTTP ingress to gmk (Tailscale-only preserved).
- No paid SaaS (Suptask API rejected). GitHub Issues + Slack free tier + OpenClaw (already installed) only.
- Multi-operator assignment/routing (solo operator — optimize for "nothing slips", not assignment).

## 3. Constraints & context

- **Solo operator.** Design for SLA/nag/escalation, not assignment. (`[[user_solo_operator_free_tools]]`)
- **Free tools only.** GitHub Issues = ticket layer; Slack free workspace `teamsibyl.slack.com`; OpenClaw already on gmk.
- **gmk is Tailscale-only, no public ingress.** GitHub/Slack cannot POST inbound to gmk. ⇒ GitHub is **write-mostly** from our side (`gh` + reconcile-on-boot); Slack interactivity uses **Socket Mode** (outbound WS). OpenClaw's only webhook adapter is Gmail — not usable for GitHub.
- **Operator-gate philosophy.** ADRs are emphatic: operator sign-off before any live-capital / model-registry / kill-switch action.
- **Prices in cents; PG is SoT everywhere** (`model_performance_series`, `chat_actions`, `alpha_event_ledger`). This design follows that convention.

## 4. Locked decisions

| # | Decision | Choice |
|---|---|---|
| D1 | Incident system-of-record | **Postgres `incidents` table is SoT; GitHub Issues is a projection.** P0 shadow-soak before prod. |
| D2 | Slack surface ownership | **Split by determinism:** deterministic control (approvals/buttons/slash) = Sibyl `slack_bolt`; conversational advisor = OpenClaw Slack channel (on-box, read-only); scheduled digests = OpenClaw cron. |
| D3 | OpenClaw reliance | **Fix `claude-cli` auth first**, add a failover-rate monitor, then enable OpenClaw advisor + cron. Deterministic paths never depend on OpenClaw uptime. |
| D4 | Auto-reopen on recurrence | **By who closed it:** open→comment+count; auto-resolved→reopen same issue (bump `reopen_count`); operator-resolved→new issue `Relates to #N`. |
| D5 (default) | Claude authority | **Advise + draft PR only.** All state-changing actions human-approved. |
| D6 (default) | Telegram | **Parallel now, retire metric-gated** after Slack soak. |

## 5. Architecture

```
  Alert stack A: AlertManager.alert()  ─┐
  Alert stack B: WebhookNotifier.notify()┼─▶  IncidentIngress (normalize + canonicalize scope)
                                         │            │
                                         │            ▼
                                         │     PG `incidents` (SoT)  ◀── partial unique index
                                         │     + transactional outbox      on signature_hash
                                         │            │  WHERE state='open'
                                         │            ▼
                                         │     IncidentProjector (poll outbox; NOTIFY = latency hint)
                                         │       ├─▶ GitHub Issue  (write-mostly, rate-limited,
                                         │       │     redacted, reconcile-on-boot)
                                         │       └─▶ Slack notice  (ONE canonical human surface)
                                         │
  Operator approvals (HALT/GATE/…) ──────┴─▶ chat_actions ──▶ Sibyl slack_bolt (Socket Mode)
                                                                Block Kit approve/deny + "Investigate"

  Conversational triage:  @sibyl in thread ──▶ OpenClaw Slack channel (on-box, MCP read-only)
  Deep triage (P2):       issue opened ──▶ IncidentInvestigator (claude --print, sandboxed, guarded)
                                             ├─▶ Issue comment: structured diagnosis
                                             └─▶ Draft PR "Fixes #N" (draft-only, human-merge)
  Scheduled flywheel:     OpenClaw cron ──▶ agent-authored digests ──▶ Slack
  Self-health:            off-box deadman (Cloudflare worker) + synthetic canary + per-stage metrics
```

**Key inversion vs the naive plan:** GitHub Issues is *not* the brain. PG `incidents` is canonical; GitHub is a lossy, write-mostly projection of the code-fixable subset. This reuses `PgEventBus` (persist→replay→NOTIFY = the transactional outbox) and `chat_actions`' idempotent-resolve DNA.

**Split-brain handled early:** both `AlertManager.alert()` and `WebhookNotifier.notify()` feed **one** `IncidentIngress` (the shared consumption point), plus a cross-stack inventory + coverage-gap check. (Verified in source: `AlertManager.alert_kill_switch`/`alert_risk_breach` bypass `notify()`.) Full stack merge remains P4; the shared consumption point lands in P0.

## 6. Data model

### 6.1 `incidents` table (migration NNN)

| column | type | notes |
|---|---|---|
| `id` | bigserial PK | |
| `signature_hash` | text | normalized composite key (§6.2) |
| `signature_debug` | text | human-readable signature for triage |
| `event_type` | text | e.g. `ledger_drift` |
| `domain` | text | e.g. `crypto`, `nfl`, or `null` |
| `entity` | text | broker/account/model/symbol; part of signature |
| `severity` | text | `critical`/`warning`/`info` — a **label, not** part of the key |
| `state` | text | `open`→`investigating`→`draft_pending_review`→`resolved`→`closed` |
| `close_reason` | text | `auto_resolved` \| `operator_resolved` \| `superseded` \| `null` |
| `first_seen_at` / `last_seen_at` | timestamptz | |
| `occurrence_count` | int | incremented on recurrence-while-open |
| `reopen_count` | int | D4 |
| `recovery_pending_since` | timestamptz | set when a recovery event schedules a close (hysteresis) |
| `investigator_run_id` | text | non-null while the investigator is mid-flight (auto-close guard) |
| `gh_issue_number` | int | the projection target; null until projected |
| `gh_last_synced_at` | timestamptz | |
| `inhibited_by` | bigint | FK → incidents.id (inhibition, §7.4) |
| `muted_until` | timestamptz | mute registry (mandatory TTL) |
| `payload` | jsonb | redacted context (§9) |

**Race-killer (Kimi):** `CREATE UNIQUE INDEX ux_incidents_open_sig ON incidents (signature_hash) WHERE state IN ('open','investigating','draft_pending_review');` — double-creation is unrepresentable even under two racing ingress workers. Ingress does `INSERT … ON CONFLICT DO UPDATE SET occurrence_count = occurrence_count+1, last_seen_at = now() RETURNING …` so the insert-or-bump is atomic.

### 6.2 Signature function

`signature_hash = sha1(f"{event_type}|{canonical_domain}|{canonical_entity}|{template_reason}")` where:
- **`canonical_entity`** is normalized upstream (`ibkr`/`IBKR`→`ibkr`) — **in `WebhookNotifier`/ingress before hashing** (Mistral); entity granularity is per-broker/account/model/symbol (two brokers = two incidents).
- **`template_reason`** strips volatile tokens: timestamps, PIDs, numeric magnitudes, fill/order IDs, UUIDs → placeholders (so "drawdown -8.1%" and "-8.4%" collapse to one signature).
- **Severity is excluded** from the key (a warning→critical escalation upgrades the existing incident's `severity` label, not a sibling).

### 6.3 State machine & D4 reopen

- recurrence while `state ∈ {open,investigating,draft_pending_review}` → `occurrence_count++`, comment on the GH issue (coalesced, §7.3). No new issue.
- recovery event → **schedule** close: set `recovery_pending_since`; a stability sweep closes only after the debounce window with no matching fault (§7.2). Close sets `close_reason='auto_resolved'`, GH issue closed with a comment. `recovered ≠ resolved`.
- recurrence after `auto_resolved` → **reopen the same issue**, `reopen_count++`.
- recurrence after `operator_resolved` (operator closed the GH issue) → **new incident row + new issue** body links `Relates to #<old>`; never silently revive the operator's decision. (Reconciled from GH-side close detection at boot, §8.2.)

## 7. Storm, hysteresis, inhibition, mute

- **7.1 Rate/coalesce:** token-bucket per `signature_hash`; recurrences within a window coalesce into a single periodic "×N since T" comment, not N comments. Global storm budget → "storm mode": collapse to one summary incident per domain, label `flapping`.
- **7.2 Auto-close hysteresis:** recovery only *schedules* a close after N minutes of stability (default 120s); any matching fault before then cancels the pending close. Reordering-safe: close-before-open is a logged no-op; open-after-close-window reopens per D4.
- **7.3 Flapping guard:** a signature exceeding a per-signature transition budget/hour gets the `flapping` label and its GH transitions are suppressed (PG keeps counting) until it stabilizes — prevents a `Restart=always` crash-loop from spamming `#sibyl-alerts`.
- **7.4 Inhibition (Kimi):** a `kill_switch` incident inhibits downstream `risk_breach`/`drawdown` incidents in the same domain/window (they're consequences); `inhibited_by` links them; inhibited incidents are recorded but not projected/paged.
- **7.5 Mute registry:** `muted_until` with **mandatory TTL** (no permanent mutes — "non-expiring mutes are how the last incident happened"); a mute is itself an operator action through `chat_actions`.
- **7.6 Event→recovery pairing table:** explicit `{event_type → recovery_event_type}` map; **unmapped pairs warn loudly** (never silent no-op); events with no natural recovery (`large_trade`, `drawdown`) get a TTL/manual-close fallback.

## 8. GitHub projection (write-mostly)

- **8.1 No Search-API dedup.** The GitHub Search API's 30 req/min secondary limit silently drops under storms → duplicate issues. **Dedup is PG-only.** GitHub is hit only for create/comment/close/label mutations, serialized through **one queue-and-backoff worker** honoring `Retry-After` and secondary-limit headers.
- **8.2 Reconcile (boot + periodic sweep).** Because gmk has no ingress, an operator closing a GH issue can't be heard in real time — so reconcile runs on boot **and on a periodic sweep** (default every 10 min): compare PG active incidents vs `gh issue list --state open --label incident`; heal both directions (missing GH issue → create; GH issue closed by operator with no PG close → mark `operator_resolved`, which is what D4 keys the reopen policy on). Embed the signature as an HTML comment `<!-- sig:abc123 -->` in the issue body for cheap exact reconciliation.
- **8.3 Bounded-queue on GitHub outage.** If GitHub is unreachable, incidents still land in PG + Slack; the projection queue drains on recovery; projection entries older than 24h (tunable) are dropped (the PG record is always retained) to bound memory.
- **8.4 Labels/branches.** Labels `incident`, `sev/{critical,warning,info}`, `domain/<d>`, `flapping`, `auto-resolved`. Investigator PRs branch under `incident/<sig>-<n>`.

## 9. Security & PR-safety

- **9.1 Secrets redaction before off-box projection.** Journalctl tails, broker error strings, account IDs, P&L must be **redacted** before anything is written to GitHub or Slack (both leave the Tailscale boundary). A single `redact()` pass on `payload` + PR body + issue body. **Audit the existing `kill_switch_investigator`** for this hole (it pushes journalctl into draft PRs today — panel-flagged possible live leak; verify + fix regardless of this project).
- **9.2 Fine-scoped PAT** (single-repo, issues+PR scope) for the projector — not a broad token.
- **9.3 Investigator tool allowlist enforced in code, not prompt** (Grok: "prompt is not a security boundary"): the investigator loads **read-only** context tools only — never `sibyl_request_halt`/`clear_killswitch`/`request_promote`/`resolve_chatops_action`. Prefer no MCP attachment (context in → diagnosis/PR out).
- **9.4 PR path blocklist:** reject any diff touching the kill-switch module, risk-limit configs, the live-capital path, the alert pipeline itself, **and `.github/workflows/**`** (CI-edit = supply-chain vector — the single most important new guardrail). Draft-only forever; human-merge; branch protection on `main`.
- **9.5 OpenClaw advisor scoped read-only.** The Slack-facing OpenClaw agent uses `attach`/per-skill `allowed-tools` limited to `sibyl_*` **read** tools; the `openclaw_patch.sh` `mcp__*` glob broadening is tightened so the advisor cannot reach write tools. All writes flow only through the deterministic `chat_actions` approval buttons.

## 10. Pipeline self-health ("who watches the watcher")

- **10.1 Off-box deadman.** Reuse the existing `deploy/cloudflare/deadman-worker` (off-box, posts to Slack). Sibyl heartbeats it each cycle; missed heartbeat pages. Add a **non-Slack escape** (email/SMS/push) for the Slack-is-down case (the missed-heartbeat path must not depend on Slack).
- **10.2 Synthetic canary.** Periodically inject a synthetic `system`-severity event end-to-end and assert an incident row + Slack post appear within 60s, else page off-box.
- **10.3 Per-stage metrics.** `received / dedup-suppressed / issue-created / gh-API-failures / claude-invocations / claude-timeouts / outbox-depth`, surfaced at `/api/portal/incident-health` (+ OpenAPI entry).
- **10.4 Socket-Mode WS watchdog** for the slack_bolt bot; disconnect → page off-box.
- **10.5 claude-cli failover monitor (D3 prerequisite).** The audit found ~64% of on-box agent turns failing (`FailoverError`, the gmk OAuth/401 class) — this degrades **both** the OpenClaw agent and the existing investigator today. Add a monitor on the agent-turn failover rate that pages when it exceeds a threshold. **Operator action:** run `claude /login` on gmk to restore the OAuth token before OpenClaw advisor/cron are made load-bearing.

## 11. Investigator response tiering (P2)

`event_type → action` matrix:
- **Infra classes** (`broker_connectivity`, `memory_pressure`, `paper_daemon_down`): **diagnosis / runbook comment only** — code can't fix an environment failure.
- **Code-fixable classes** (`ledger_drift`, `positions_reconcile_drift`, `stan_convergence_failure`): **draft PR**, but only on **2nd occurrence with precedent** (first occurrence = diagnosis comment).
- Guardrails: concurrency semaphore (1–2), per-signature cooldown (6–24h), daily invocation budget (fall back to template-only when exceeded), pause entirely under storm-mode or active kill-switch, timeout **900s → ~150s** + a >30%-timeout circuit breaker, run under OpenClaw `sandbox` (Docker isolation) or a separate low-priv user. Investigator never closes the issue; it emits a lesson only on human confirm.

## 12. Phasing

| Phase | Deliverable | Exit criteria / gate |
|---|---|---|
| **P0 — Incident core + shadow soak** | `incidents` table + migration; signature/normalization; `IncidentIngress` unifying both alert stacks; storm/hysteresis/inhibition/mute; **dry-run projector** (logs the issues it *would* open — no GitHub writes); replay harness. Cross-stack alert inventory + coverage-gap check. | Replay harness: a 500-event storm → ≤5 issues, ≤2 transitions/signature/hr, zero double-creates; coverage report shows which alert paths reach ingress. **No GitHub writes until this passes.** |
| **P1 — Projection + Slack notice + approvals + self-health** | Turn on the PG→GitHub projector (rate-limited, redacted, reconcile-on-boot); one canonical Slack notice; **Sibyl `slack_bolt` Socket-Mode approvals** (Block Kit approve/deny + "Investigate" button → `chat_actions`); off-box deadman + canary + metrics + WS watchdog. Point `SLACK_CHANNEL_*` at `#sibyl-alerts`; `.env.example` Slack-keys hygiene. | Real incidents appear as deduped GH issues; operator can approve a HALT from Slack; canary + deadman green; a week of soak with zero missed alerts (log-diffed). |
| **P2 — Guarded auto-triage + OpenClaw advisor** | Generalize `kill_switch_investigator` → `IncidentInvestigator` behind §11 (action matrix, code-enforced allowlist, path/workflow blocklist, budget, redaction, sandbox). Configure OpenClaw Slack advisor channel (read-only) **after** D3 auth fix. | Investigator posts a correct diagnosis on a real incident; a draft PR passes CI on a code-fixable class; advisor answers `@sibyl` with real MCP context. |
| **P3 — Telegram retirement + lesson loop + mute TTL + cron digests** | Retire Telegram (metric-gated: ≥95% acks via Slack for 2 weeks + a synthetic game-day + ≥1 real critical handled). Incident→lesson feedback (human-confirm). OpenClaw cron flywheel digests. | Telegram off with no coverage loss verified by log diff. |
| **P4 — Full alert-stack merge** | Deeper `AlertManager`/`WebhookNotifier` unification beyond the shared consumption point; single event taxonomy + severity mapping + mute registry. | One alert stack; divergence metric = 0. |

**P1c.1 (2026-07-29, sub-phase of P1 — noise reduction):** `IncidentIngress` now projects a recurrence to Slack/GitHub ONLY on a severity escalation (migration 058's `pending_escalation` marker, CAS-cleared post-projection) — plain recurrences bump `occurrence_count` silently; a daily 9am-ET Slack digest (`incident_digest.py` + `scripts/incident_digest.py` + `sibyl-incident-digest.timer`) keeps chronic low-severity incidents visible between escalations; snooze now lands on the NEXT 9am ET rather than literal-tomorrow. Spec: `docs/superpowers/specs/2026-07-29-incident-p1c1-noise-reduction-design.md`.

## 13. Testing

- **Replay harness (P0):** feed recorded/synthetic event streams (including storms, reordered recovery-before-open, flapping crash-loops, escalation warning→critical) through ingress+dedup+hysteresis; assert the P0 exit criteria. Property test: no two `open` rows share a `signature_hash`.
- **Dedup unit tests:** signature normalization (scope case-folding, volatile-token stripping), severity-not-in-key, entity granularity.
- **Projector tests:** rate-limit backoff honoring `Retry-After`; reconcile-on-boot heals both directions; redaction removes secrets from issue/PR bodies.
- **Slack approval tests:** Block Kit action → `chat_actions.resolve` idempotency; Socket-Mode disconnect → watchdog fires.
- **Investigator tests (P2):** tool allowlist rejects write tools; path/workflow blocklist rejects forbidden diffs; budget/cooldown enforced.
- All via `uv run pytest`; `just pre-push` before push.

## 14. Failure modes catalogued (from panel)

Dedup-key too coarse → immortal merged issues; volatile tokens in reason → issue-per-recurrence; recovery reorder → zombie/immortal issue; investigator mid-flight vs recovery → closed issue with a live PR; crash-loop flapping → channel spam; Search-API dedup → silent duplicates under storm; LISTEN/NOTIFY loss on restart → dropped incident; secrets in journalctl → off-box leak; full-MCP investigator → autonomous halt/clear/promote; `.github/workflows` edit → supply-chain; worktree collisions under concurrent investigators; notification DDoS on a solo operator; hosted-advisor context asymmetry. Each is mitigated by a §6–§11 mechanism.

## 15. Open items / risks

- **[operator]** `claude /login` on gmk (D3 prerequisite) — I cannot do this.
- **[verify]** Existing `kill_switch_investigator` secrets-redaction hole (§9.1).
- **[cosmetic]** OpenClaw unit `Description`/`OPENCLAW_SERVICE_VERSION` says `v2026.4.27`; running `2026.7.1-2` — deploy-hygiene drift.
- **Conflict resolved:** D4 reconciles Grok (never-reopen) vs Kimi (always-reopen) by close-reason.
- **OpenAI panel leg** errored (quota) — 6/7 legs; consensus was nonetheless unanimous on the must-fixes.

## 16. References

- Panel critique (verbatim, 6 legs): `docs/superpowers/specs/2026-07-24-panel-critique.md`
- Existing substrate: `monitoring/webhooks.py` (`notify`, `_chat_action_hook` seam, `ALL_EVENT_TYPES`), `monitoring/alert_manager.py`, `chat_ops/actions.py` (`ALERT` kind, lifecycle), `learning/kill_switch_investigator.py` (triage precedent), `learning/pg_event_bus.py` (outbox precedent), `monitoring/slack_app.py` (slack_bolt Socket Mode), `mcp/server.py` (tool surface), `deploy/cloudflare/deadman-worker` (off-box deadman).
- OpenClaw: `docs/openclaw/*`, live `2026.7.1-2`; Slack channel + cron available-unconfigured; webhooks Gmail-only.
