# Panel critique — Slack + GitHub-Issues incident/triage design (2026-07-24)

Provenance for `2026-07-24-slack-github-incident-triage-design.md`. Full external-model design review via `expert-panel/panel_consult` (reasoning_effort=high). **6 of 7 legs responded** (Gemini, Grok, DeepSeek, GLM, Kimi, Mistral); **OpenAI errored** (quota). Consensus on the must-fixes was nonetheless unanimous. Claims below were reconciled against source before acceptance.

## Verdict

Directionally right, but **invert ownership (Postgres = SoT, GitHub = lossy projection)** and move three deferred things forward: **split-brain unification, pipeline self-health, investigator safety scoping.** The naive version (filesystem dedup, LISTEN/NOTIFY-only, GitHub-Search dedup, fire-a-PR-on-every-critical) is unsafe as a ticket-of-record.

## Consensus (≥3 legs each)

1. **PG is source-of-truth; GitHub Issues is a projection — never the dedup store.** (6/6)
2. **Dedup key = normalized composite signature** (event_type + domain + entity, template-normalize the reason, strip timestamps/PIDs/magnitudes); `(event_type)` or `(domain,reason)` is too coarse. Severity is a label, not a key field. (6/6)
3. **Move filesystem/24h dedup → Postgres.** (6/6)
4. **Fix split-brain (AlertManager vs WebhookNotifier) earlier than P4** — unify at least the consumption point in P0/P1. (6/6)
5. **The alert pipeline has no self-health / deadman — critical missing gap.** External heartbeat + synthetic canary. (6/6)
6. **Don't fire draft-PRs on all critical types — tier by an event→action matrix** (infra = diagnosis/runbook; code-fixable = PR). (6/6)
7. **Restrict the investigator's tools in code, not the prompt; no state-mutating MCP.** (5) — Grok: *"Prompt is not a security boundary."*
8. **Concurrency cap (1–2), per-signature cooldown, daily invocation budget.** (6)
9. **Storm back-pressure: per-signature token-bucket, recurrence coalescing, storm circuit breaker.** (6)
10. **Auto-close needs a settle/debounce window (30–120s) + hysteresis; recovery only *schedules* a close.** (6)
11. **Explicit `event_type→recovery_event_type` pairing table; unmapped warns (not silent no-op).** (5)
12. **The real GitHub limit is *secondary*/abuse limits — Search API 30/min — not the 5000/hr primary.** (5)
13. **Redact secrets before any off-box (GitHub/Slack) projection.** (5) — Kimi: this hole *"likely already exists in the kill-switch investigator's draft PRs."*
14. **Two-Claude split is a sound trust boundary; the issue thread is the context contract; label authorship.** (6)
15. **Move Slack approvals earlier / swap P2↔P3** — the Telegram poller is disabled-by-design, so there is *no functional approval path* otherwise. (4)
16. **Telegram retirement must be metric-gated, not calendar-gated.** (5)
17. **Add a P0 shadow/dry-run soak + replay harness with testable exit criteria.** (4)

## Dissents / unique insights (verbatim)

- **Kimi (inhibition):** *"kill_switch firing should inhibit downstream risk_breach/drawdown tickets — they're consequences, not incidents."*
- **Kimi (workflow guardrail):** *"Block diffs touching `.github/workflows/**` (a PR that modifies CI is a supply-chain vector — this is the single most important new guardrail)."*
- **Kimi (race-killer):** *"a partial unique index on `signature_hash WHERE state='open'` … makes double-creation impossible even with two racing bridge instances."*
- **Kimi (delivery):** *"LISTEN/NOTIFY does not queue. Daemon down or reconnecting when the NOTIFY fires = event gone … disqualifying for the ticket layer of record."*
- **Kimi (recovered≠resolved):** *"paper_daemon_recovered means the process restarted, not that the OOM that killed it is fixed."* And *"Single silence/mute registry with mandatory TTL … Non-expiring mutes are how your last incident happened."*
- **GLM (Search limit):** *"The Search API has a 30 requests/minute secondary rate limit … under a storm you'll get 403s and silently drop dedup."* And *"If the generalized investigator attaches the full MCP server, Claude can autonomously halt trading, clear kill switches, promote models, and resolve pending operator actions."*
- **GLM (no ingress):** *"You have NO public ingress … don't poll. Treat GitHub Issues as write-mostly from your side."*
- **Grok (attention DDoS):** *"Solo human + critical @-mentions + GH-for-Slack + investigator comments + hosted Claude = notification DDoS."*
- **Grok (never reopen):** *"Never reopen a closed issue automatically. Comment + open a new issue linked with `Relates to #N`."* — **conflicts with Kimi (reopen same issue, track `reopen_count`).** Resolved in spec by close-reason (D4).
- **Gemini (worktree collisions):** *"If 3 criticals fire at once, 3 headless Claudes will concurrently check out git worktrees … You will get locked refs and merge conflicts."*
- **DeepSeek (timeout):** *"900s is huge; 120s is plenty for a first-pass diagnosis."*
- **Mistral (canonicalize scope):** *"If scope_entity is … `ibkr` vs `IBKR`, dedup fails → spam. Canonicalize scope in WebhookNotifier before ingestion."*

## Verdicts on debated choices

- **GitHub Issues vs `chat_actions`:** GitHub is fine **as a projection, not SoT**; build a new `incidents` table sharing chat_actions' DNA rather than overloading chat_actions (its state machine is the wrong shape for long-lived incidents). Keep GH for `Fixes #N` linkage, search/history, the connector, and GitHub mobile push as an independent channel.
- **Two-Claude split:** keep it — sound trust boundary — but narrow the advisor to riding on the headless agent's structured issue comment; don't punch an MCP hole for the advisor.
- **Phasing:** all six argued split-brain must move earlier than P4; swap P2↔P3 (approvals before investigator); add a P0 shadow soak.

## Actionable list (folded into the spec)

**[must-fix]** PG-SoT `incidents` table + partial-unique-index; normalized signature + upstream scope canonicalization; no Search-API dedup (queue+backoff writer); transactional outbox + poll + reconcile-on-boot; investigator tool allowlist in code; event→action matrix; pipeline self-health (off-box deadman + canary + metrics + WS watchdog); split-brain fixed in P0/P1; secrets redaction + fine-scoped PAT; PR-safety (path blocklist + block `.github/workflows/**` + draft-only + human-merge).

**[should]** investigator storm controls (concurrency/cooldown/budget, pause under storm/kill-switch); bridge storm controls (token-bucket, coalescing, storm-summary); auto-close hysteresis + pairing table; swap P2↔P3 + P0 shadow soak; un-block approvals in P1 via slack_bolt; investigator timeout 900→~150s + sandbox; issue-thread as context contract + labelled authorship; mute registry TTL + daily divergence check; Telegram metric-gated retirement.

**[consider]** inhibition rules; richer incident lifecycle in PG (open→investigating→draft_pending_review→resolved→closed) + `<!-- sig -->` reconciliation marker; operator attention-budget + silent hours + last-resort escalation; incident→lesson loop (human-confirm); bounded-queue on GitHub outage; callback-URL bridge-liveness check.
