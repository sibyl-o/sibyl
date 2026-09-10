# Dashboard Re-Examination — 2026-05-14

## Context

User asked for a "re-examine the entire dashboard as before" via the ultraplan workflow. The two predecessor audits are:

- **2026-05-02 dashboard audit** — 8 workstreams (security / code / data-flow / tests / OpenAPI / frontend-smoke / expert-panel / summary). Deliverable at `docs/audits/dashboard_2026-05-02/`. Found 5 CRITICAL + 10 HIGH + 12 MEDIUM + 6 drift items. Headline: XSS chain → API key exfil; settlement→WS pipeline didn't exist; halt write non-atomic.
- **2026-05-13 logging & traceability audit** — 11 section sub-docs + top-level. Deliverable at `docs/audits/2026-05-13/`. Anchored on the multi-domain outage postmortem (`docs/postmortems/2026-05-13-multi-domain-outage.md`). Headline: 6/6 logical hops carry trace_id within Python, but two breaks at PG-event-bus and Python↔OCaml IPC; halts panel doesn't read kill-switch trip events from `sibyl_events`.

Since the 2026-05-02 audit there have been **40+ PRs (#48 → #81)** including a new postmortem and 12 P0/P1/P2 action items. Since the 2026-05-13 audit there have been **12 PRs (#70 → #81)**. Two new dashboard pages exist that were NOT in the May 2 audit: `cicd.html`, `settings.html`. The Live tab gained a risk-gates panel that was removed again in PR #75 (R-LIVE-1 banner cleanup). PR #71 wired KillSwitch event-bus traceability; PR #78 wired AuditTrail onto LiveTrader + nightly rotation; PR #80 fixed a dashboard per-ticker canary freshness bug.

## Live Anchor (gmk, captured 2026-05-14 ~17:41 UTC)

| Signal | Value | Verdict |
|---|---|---|
| Uptime | 3d 13:39 (since 2026-05-11 04:02 EDT kernel-reboot) | No new reboot — same anchor as the postmortem |
| `/etc/sibyl/env` perms | `0640 root:sibyl` | ✅ Postmortem fix held |
| Failed system units | `sibyl-borg-backup` (1) — `Repository /home/sibyl/backups/borg-repo does not exist` | New regression after Tier 4 borg landing (PR #58/#62/#63/#64/#65/#66) |
| Failed user units | `sibyl-daily-digest` (1) — `claude CLI failed (timeout or error)` at 09:00:32 today | Same as 2026-05-12 incident — claude OAuth still invalid |
| IBKR probe | GREEN, 1823 consecutive successes | ✅ |
| Data freshness | `stale_count=0` (postmortem flagged 18 stale; now 0) | ✅ |
| Risk gates | All 7 layers `currently_tripped=false`, `trips_recent=0` | Live engine healthy |
| **Active halts** | **4 stuck** (Economics / Crypto / NHL / MLB), all `reason=auto_halt`, `halted_at=null`, ages 9–55s | **SAME PATTERN AS POSTMORTEM** — halts panel still reading from paper-state, not from `sibyl_events` |
| `sibyl_events` last 7d | `settlement: 77`, `trip: 5`, `festina.run_completed: 1` | Trip events ARE persisted (PR #71 worked) — but halt panel doesn't join them |
| `sibyl_events` ILIKE '%kill%' OR '%halt%' | 0 rows | PR #71 used `event_type='trip'` — query the right name |

**The headline finding writes itself**: the postmortem's P1 §7 (KillSwitch → sibyl_events) DID land in PR #71, but the **halts panel was never re-pointed to read the persisted reason**. The recovery-checklist text on `/api/portal/halts/active` still says "reason wasn't persisted" — but it IS, the panel just doesn't read it. This is the canonical failure mode the audit must surface.

## What's Already Audited (don't re-do)

From `docs/audits/dashboard_2026-05-02/00_summary.md`:
- SQL parameterization
- Bearer middleware fail-closed default
- Path traversal rejection at live layer
- CSP header presence (verbatim captured)
- All 12 pages, 21 static assets, 10 API endpoints, `/ws/live` smoke-passed at the time
- chatops `_safe_source_name` allowlist
- No hardcoded secrets

From `docs/audits/2026-05-13/`:
- Logging substrate inventory (structlog / TradeLogger / AuditTrail / PgEventBus / LogQueryEngine / drift monitors / ibkr_connectivity / OCaml log.ml)
- Trace-ID chain end-to-end (within Python: ✓; across PG event bus: ✗ pre-PR-#71; across OCaml IPC: ✗)
- Heartbeat / freshness — 28 sources, two-cycle gate, 6h cooldown, SPOF via EnvironmentFile (now fixed)
- 11-section panel inventory with code-path mapping
- Doc-vs-code drift catalog (audit-trail 8 vs 9 event types — fixed in PR #76)

This audit must **build on**, not repeat, those findings.

## Workstreams (parallel investigators)

Each workstream emits one report file under `docs/audits/2026-05-14/`. The agents run in parallel via the Agent tool.

### W1 — Postmortem action-item status ledger
**Goal**: did each of the 12 P0/P1/P2 actions from `docs/postmortems/2026-05-13-multi-domain-outage.md` actually land?
**Method**:
1. Read the postmortem; enumerate the 12 action items with their IDs (P0-1 … P2-N).
2. For each: `git log --grep=<action keyword>` + file:line lookup + PR number where it landed (or `MISSING`).
3. Output a table: ID / description / status (LANDED / PARTIAL / MISSING / SUPERSEDED) / commit / file:line / residual gap.
**Critical**: action 7 (`KillSwitch._trigger → sibyl_events`) is LANDED but the read path is NOT joined — flag as PARTIAL with the live-anchor evidence above.
**Deliverable**: `docs/audits/2026-05-14/01-postmortem-action-status.md`.

### W2 — Halt panel split-brain deep-dive
**Goal**: pin down exactly why the dashboard surfaces 4 halts with `reason=auto_halt` and `halted_at=null` when `sibyl_events` has the trip reason.
**Method**:
1. Trace `/api/portal/halts/active` handler → its data source(s).
2. Identify the schema mismatch between paper-state `kill_switch.triggered` (bool) and `sibyl_events` (timestamped event rows).
3. Reproduce the 4-halt latch in a minimal integration test fixture.
4. Propose a fix: either (a) join the latest `trip` event in the halts query, or (b) write a `.halted` file on KillSwitch trip and read it.
5. Cross-check against the `test_kill_switch_recovery.py` integration test from PR #69 — what does it assert? Does it cover the read path?
**Deliverable**: `docs/audits/2026-05-14/02-halt-panel-split-brain.md` with a P0 fix proposal.

### W3 — PR diff sweep #70 → #81
**Goal**: catalog every dashboard/portal/security/risk change since the May 13 audit.
**Method**:
1. `git log --oneline 376f3ce5..HEAD` → 12 commits.
2. For each: `git show --stat` + brief summary of dashboard-relevant lines.
3. Flag any new `/api/*` routes, new templates, new security boundary changes (auth middleware, CSP, header changes), new event_types in sibyl_events.
4. Cross-reference against `docs/api/portal_openapi.yaml` — did the spec drift?
**Deliverable**: `docs/audits/2026-05-14/03-pr-sweep-since-may13.md`.

### W4 — New surface audit: cicd.html + settings.html
**Goal**: these two pages were added between May 2 and today and have never been audited. Do they leak the same XSS / CSRF / auth-bypass patterns the May 2 audit found and fixed elsewhere?
**Method**:
1. Read both templates + their backing routes.
2. Run security-vulnerability-scanner subagent against just these files.
3. Verify CSP nonces, no inline `<script>` without nonce, no `dangerouslySetInnerHTML`-equivalent string concat into HTML.
4. Test auth: do the routes require Bearer/X-API-Key? Are mutating endpoints (if any) behind chatops approval?
5. Smoke-test `https://sibyl.oldham.io/cicd` and `https://sibyl.oldham.io/settings` with curl + the existing X-API-Key.
**Deliverable**: `docs/audits/2026-05-14/04-new-surface-cicd-settings.md`.

### W5 — Integration-test backbone status
**Goal**: the 6 integration tests from PR #69 are an executable audit. Are they still green? Have any xfails turned into xpass (= bugs got fixed)? Any new test gaps?
**Method**:
1. Run `uv run pytest tests/integration/ -v --no-header 2>&1 | tail -60`.
2. For each test file: count xpass/xfail/pass/fail.
3. xpass migrations = action items that landed; promote them out of xfail.
4. fail = regression introduced in last 12 PRs; flag as P0.
5. Cross-reference the test names against postmortem action items.
**Deliverable**: `docs/audits/2026-05-14/05-integration-tests-status.md`.

### W6 — Doc-vs-code drift recheck
**Goal**: the May 13 audit flagged drift in CLAUDE.md (8 vs 9 audit event types), monitoring/README.md, deploy/README.md. PR #76 supposedly fixed them.
**Method**:
1. Re-grep each doc claim from the May 13 gap matrix.
2. Verify against current code.
3. Output verdict per row: HOLDS / PARTIAL / STILL BROKEN / SUPERSEDED.
4. Additionally: check CLAUDE.md statistics block (914 Python files, 18,967 unit tests, etc.) for staleness — these change with every merge.
**Deliverable**: `docs/audits/2026-05-14/06-doc-drift-recheck.md`.

### W7 — Live-state evidence anchor
**Goal**: capture today's panel-by-panel state once, for citation by W1–W6.
**Method**:
1. SSH gmk; source dashboard token; curl every `/api/*` endpoint; save JSON to `docs/audits/2026-05-14/snapshots/<endpoint>.json`.
2. Sanitize: redact any token-shaped strings, account IDs.
3. Cross-reference against the May 13 snapshot directory for drift.
**Deliverable**: `docs/audits/2026-05-14/snapshots/` + `07-live-state-anchor.md` (one-liner per panel + drift-vs-May-13).

### W8 — Synthesis & prioritization (sequential, runs LAST)
**Goal**: produce the top-level audit doc + index.
**Method**:
1. Read W1–W7 outputs.
2. Compose `docs/audits/2026-05-14/00-summary.md`:
   - Top 5 findings with file:line + severity
   - Gap matrix (claim ↔ code ↔ runtime)
   - P0/P1/P2 action list, each mapped to a PR or file:line
   - Two-line "what this audit verified is OK" so future audits don't re-check
3. Compose `docs/audits/2026-05-14/README.md` — index linking all 7 sub-docs + summary.
4. Open one tracker issue per P0 (manual after user approval).

## Discovery handling (carried over from May 13 plan)

Out-of-scope discoveries during execution — code bugs, dead scrapers, stale registry rows — go to `TaskCreate`. The audit doc still calls them out; the task list prevents disappearance.

Examples to expect:
- The 4-halt latch on production today (in scope — W2)
- `sibyl-daily-digest` claude CLI auth (out of scope — file as P1 ops task)
- `sibyl-borg-backup` repo-not-initialized regression (out of scope — file as P1 ops task)
- Likely more during the panel-by-panel pass

## Out of scope for this pass

- Code edits to fix the halt panel split-brain (W2 produces a proposal; the PR is a follow-up).
- Re-running the May 2 + May 13 audits' verified-OK items (path traversal probes, SQL param checks, etc.).
- OCaml IPC correlation-ID design — May 13 audit already framed this as "deeper effort", still deferred.
- Performance / load testing — separate concern.

## Deliverable layout

```
docs/audits/2026-05-14/
├── 00-summary.md
├── 01-postmortem-action-status.md
├── 02-halt-panel-split-brain.md
├── 03-pr-sweep-since-may13.md
├── 04-new-surface-cicd-settings.md
├── 05-integration-tests-status.md
├── 06-doc-drift-recheck.md
├── 07-live-state-anchor.md
├── README.md
└── snapshots/
    ├── api-portal-halts-active.json
    ├── api-portal-risk-gates.json
    ├── api-data-freshness.json
    ├── api-broker-ibkr-status.json
    ├── api-portal-worklist.json
    ├── api-portal-domain-health.json
    ├── api-portal-alpha-funnel.json
    ├── api-ipc.json
    ├── api-portal-festina-details.json
    ├── api-audit-trail.json
    ├── api-strategies.json
    ├── api-portal-opportunities-snapshot.json
    ├── api-portal-chatops-digests.json
    └── api-portal-chatops-scrapers.json
```

## Critical files & references

| File | Why it matters this pass |
|---|---|
| `docs/postmortems/2026-05-13-multi-domain-outage.md` | Anchor for W1 action-status ledger |
| `docs/audits/2026-05-13/` | Predecessor audit — W6 doc-drift recheck targets |
| `docs/audits/dashboard_2026-05-02/` | Predecessor audit — list of verified-OK items |
| `src/sibyl/monitoring/portal_routes.py` (3,790 LOC) | Most `/api/portal/*` handlers, including the halts route |
| `src/sibyl/monitoring/ops_dashboard.py` (2,860 LOC) | `_DATA_SOURCES` + dashboard mount |
| `src/sibyl/monitoring/static/portal/pages/cicd.html` | NEW since May 2 audit — W4 target |
| `src/sibyl/monitoring/static/portal/pages/settings.html` | NEW since May 2 audit — W4 target |
| `src/sibyl/risk/kill_switch.py` | Where PR #71 wired event-bus emission; W2 verifies the read path |
| `src/sibyl/learning/pg_event_bus.py` | PR #71 + integration test backbone |
| `tests/integration/risk/test_kill_switch_recovery.py` | xfail rows are postmortem action items in executable form |
| `tests/integration/test_endpoint_smoke.py` | W5 entry point — every `/api/*` returns 200 |
| `scripts/recover_2026-05-13_outage.sh` | Recovery codification — re-readable by W1 |
| `docs/api/portal_openapi.yaml` | W3 drift target |
| `CLAUDE.md` | W6 drift target (statistics, audit-trail event count) |

## Verification (how to know the audit is right)

1. Every gap-matrix row cites a file:line; spot-check 5 random rows by running the cited commands.
2. Each W1 action-item row cites a commit hash; verify the commit exists.
3. W2's proposed halt-panel fix must include the SQL or Python that joins `sibyl_events` to the halts response (not just hand-wave).
4. W5's xpass-promotion list must compile (`pytest --strict-markers` does not error after the proposed `xfail` removals).
5. W7's snapshots are valid JSON (`jq . < file` does not error).
6. W8's summary must explicitly link each P0/P1/P2 recommendation to either (a) a postmortem action ID, or (b) a specific file:line.

## Open thread for ultraplan refinement

Items where I'd value the cloud's second pass:
- Is the W2 fix proposal "join sibyl_events latest trip" the right shape, or should we add a separate `.halted` sidecar file (the recovery-checklist text already references one)?
- Should W4 (cicd / settings audit) include a frontend-smoke browser run, or is curl-level coverage enough?
- The 12 PRs since May 13 include traceability + audit-trail wiring (#71, #78, #73). Is there a separate verification effort needed for those, or does the integration test backbone in W5 fully cover it?
- Should the daily-digest claude CLI failure be in scope (operator-fix) or out of scope (ops task)? Currently flagged as out-of-scope ops task.
