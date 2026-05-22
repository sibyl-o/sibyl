# Dashboard Audit — 2026-05-21 — Bootstrap

**Worktree**: `/Users/dro/rice/sibyl-dashboard-audit`
**Branch**: `claude/dashboard-audit-2026-05-21` (off `main`)
**Predecessors**: `docs/audits/dashboard_2026-05-02/`, `docs/audits/2026-05-13/`, `docs/audits/2026-05-14/`
**Today's parallel plan** (DO NOT collide): `.serena/memories/plans/2026-05-21_lets-take-a-look-enumerated-puffin.md` (CI/CD page redesign)

## Why a 4th audit pass

Three prior dashboard audits left a tail of items that survived their session's PR cascade:

| Source | Status of session's closeout PRs | Tail items |
|---|---|---|
| 2026-05-02 (1st pass, 8-workstream) | Most CRITICAL/HIGH shipped 04-25/05-02; chatops + portal landed | Settlement→WS pipeline (still not wired), atomic halt writes (partial) |
| 2026-05-13 (postmortem) | P0/P1-1..P1-8 shipped via PRs #69–#79 | **P2-9/10/11/12 all MISSING in code** |
| 2026-05-14/15 (3rd pass, 9-PR cascade) | P0-A/B/C + P1-A/C/D/E/F all shipped | Pattern observations → linters; P1-B env split deferred to v1.1 |

Plus 2026-05-16 v0.4.0 closeout introduced **C13 candidate** (observability-pairs linter) for v1.1 readiness and reaffirmed "write-path-only fix" as a *4th-time recurrence*.

Plus 2026-05-20 verify pipeline surfaced festina-substrate gaps that the dashboard renders silently as stale data.

## Audit scope (this pass)

### Tier 1 — verify previously-closed items actually closed

Pattern from prior audits: "fix landed" + 14 days = ~30% chance the fix is now silently broken (test-fixture drift, write-path-only-fix, branch-switch collision losses). All five below get a *runtime verification* on gmk, not just a code-diff check.

1. **P0-C XSS sweep (PR #141)** — fleet-wide `StatCard.render` escape + `safeClassName` allowlist
   - Verify: grep all `StatCard.render` callers across 13 pages; confirm none re-introduced unescaped `innerHTML` writes after 2026-05-16
   - Anchor: `static/portal/components/stat-card.js` + 13 `*.html` callers

2. **Halt panel split-brain (PRs #89/#92/#93)** — `sibyl_events` join + case fix + reconciliation_escalation mapping
   - Verify: `ssh gmk; curl /api/portal/halts/active`; confirm 4 latched halts (if still latched) surface real reason + threshold + trace_id
   - Cross-check: P1-C re-trip loop shipped via PR #123 (2026-05-15) — has the latch count gone down?
   - Anchor: `src/sibyl/monitoring/decision_support.py:list_active_halts`

3. **OpenAPI drift gate (PR #140)** — `scripts/check_portal_api_drift.py --strict-added` wired into CI lint
   - Verify: (a) gate runs in `test.yml`; (b) routes added 2026-05-16→today are in `docs/api/portal_openapi.yaml`; (c) zero accumulated drift
   - Anchor: `.github/workflows/test.yml` + `docs/api/portal_openapi.yaml`

4. **KillSwitch C4 soak counter (PR #123)** — 30-day window started 2026-05-16, 5 days in today
   - Verify: `journalctl -u <trader>.service --since 2026-05-16 | grep kill_switch_trip` shows zero on gmk
   - Anchor: ADR-006 C4

5. **9-event-type AuditTrail (PR #78)** — 9 calls in LiveTrader
   - Verify: tail `trading_audit.jsonl` on gmk for event-type distribution (should show all 9 types over recent runs, not just ORDER_SENT/ORDER_FILL)
   - Anchor: `src/sibyl/execution/live_trader.py`

### Tier 2 — pull-forward open items from TODOS.md

Each is dashboard-relevant; each got rolled forward across 1–3 prior sessions.

6. **P2-C postmortem P2-9/10/11/12** — all MISSING in code
   - Now un-blocked (P0/P1 all shipped). Read `docs/postmortems/2026-05-13-multi-domain-outage.md §P2`, scope each, decide ship-now vs defer-with-rationale.

7. **Festina sources stale-data surfacing** (2026-05-20 verify pipeline)
   - `data/festina/{dark_pool,insider,options_flow}.json` last written 2026-04-22 — 29 days stale today
   - `accumulation` (0.20) + `analyst` (0.13) + `fundamentals` (0.11) — NO producer at all
   - Dashboard reads via `FileBackedSource` with no freshness gate
   - Scope: (a) timer drift root-cause (`sibyl-festina-uw-scoring.service`); (b) dashboard stale-data badge; (c) drop-weights-to-0.0 vs ship producers decision

8. **`ibkr_reconciler_zero_rows`** — `sibyl-paper-futures.service` alive 17+h but zero scan/signal/edge activity
   - Dashboard surfaces "CLEAN" hourly reconciliations but no actual trading
   - Scope: scanner side vs IBKR data flow vs TSMOM warm-up clock

### Tier 3 — pattern-linter scope docs (C13 work)

Per 2026-05-16 closeout: "Write-path-only-fix anti-pattern audit — recurred FOUR times." Per 2026-05-14 closeout: "Three layers of integration-test rot in one file." Both are ADR-006 C13 candidates for v1.1.

9. **`scripts/check_observability_pairs.py` scope doc** — every `sibyl_events.publish_X` / `audit_trail.append` site must have a matching read path in `portal_routes.py` or `ops_dashboard.py`. **Output: scope doc + LOC estimate, not the linter itself.**

10. **`scripts/check_test_api_drift.py` scope doc** — every `monkeypatch.setattr(mod, "x", ...)` must reference a name still exported by `mod`. **Output: scope doc + LOC estimate, not the linter itself.**

### Tier 4 — deferred (re-scope only, don't ship)

11. **`paper_soak_progress` dashboard panel** (Phase B M-sized) — surface day-N-of-28 for shadow-soaking candidates. Currently `equities_v8c` is day 28/28 today (forced-revisit calendar trigger); `equities_v9_20260510_fmpfix` is candidate awaiting promotion decision. Scope: layout + data source (`model_revalidations` table + registry status) + endpoint shape.

12. **P1-B env split** — Postmortem P1-5; `/etc/sibyl/env.secrets` + `env.config`. **Deferred to v1.1 per plan.** Don't touch unless an incident re-prioritizes.

## What's explicitly out of scope

- CI/CD page redesign (`/cicd`) — parallel session is driving this via the `enumerated-puffin` plan; don't collide
- Any new dashboard panels (operator hasn't asked; activation-over-construction)
- Settlement→WS pipeline build-out (multi-week project; not an audit deliverable)
- v8c soak verdict / v9 promotion decision (operator call, not audit)
- ADR-002 §71 doc-vs-code wording (P2-F, cosmetic)

## Sequencing

**Day 1** (4–6h): Tier 1 verifications (1–5) — fastest ROI; either everything holds (audit completes with a "still healthy" verdict) or one of them broke (immediate fix becomes the audit's main PR).

**Day 2** (4–6h): Tier 2 items 7 + 8 (festina + ibkr_reconciler_zero_rows) — both are surfacing-bug-or-real-bug investigations. Either ships a fix or a documented "is working as designed" rationale.

**Day 3** (4h): Tier 2 item 6 (P2-9/10/11/12) — read postmortem §P2, write decision doc.

**Day 4** (2–3h): Tier 3 — scope docs only.

## Deliverables

| Artifact | Path |
|---|---|
| Audit summary | `docs/audits/2026-05-21/00-summary.md` |
| Per-tier findings | `docs/audits/2026-05-21/01-tier1-verifications.md` ... `04-tier3-linter-scope.md` |
| Live anchor snapshots | `docs/audits/2026-05-21/snapshots/` |
| Closeout PR | `audit(dashboard): 2026-05-21 re-examination` |
| TODOS.md update | New section: `Open — Session 2026-05-21 (dashboard 4th-pass audit)` |
| Auto-memory | `project_session_closeout_2026-05-21.md` |

## Anchors before starting

```bash
# 1. Confirm we're on the right branch / worktree
cd /Users/dro/rice/sibyl-dashboard-audit
git branch --show-current  # → claude/dashboard-audit-2026-05-21

# 2. Seed worktree-local venv (avoids parent VIRTUAL_ENV leak)
unset VIRTUAL_ENV
uv sync --extra dev

# 3. Snapshot gmk live state (Tier 1 #2, #4, #5 anchor)
ssh gmk 'curl -s -H "Authorization: Bearer $SIBYL_DASHBOARD_TOKEN" \
  http://localhost:8271/api/portal/halts/active' > /tmp/halts-2026-05-21.json
ssh gmk 'journalctl -u sibyl-paper-equities --since 2026-05-16 | grep -c kill_switch_trip'
ssh gmk 'tail -200 /home/sibyl/sibyl/data/trading_audit.jsonl | jq .event_type | sort -u'

# 4. Pre-flight CI sanity (Tier 1 #3)
.venv/bin/python scripts/check_portal_api_drift.py --strict-added
```

## Pattern guardrails (from prior audits)

- **Read paths must be verified after every write-path fix.** If this audit ships a `sibyl_events` or `audit_trail` write change, grep `portal_routes.py` / `ops_dashboard.py` for a corresponding read before declaring done.
- **`git branch --show-current` before every `git commit`.** Branch-switch hook fired mid-edit 3× during the 05-14/15 session; the worktree pattern should prevent it but verify.
- **`ruff format --check src/ tests/`** before pushing — CI runs both `ruff check` AND `ruff format --check`; only running the first burned 3 CI cycles on 04-27.
- **`unset VIRTUAL_ENV`** at every shell entry — 2026-05-20 lesson re sibling-worktree `.venv` leak.
- **"File modified since read"** = silent re-read, not user intent inference (2026-05-20 lesson).
