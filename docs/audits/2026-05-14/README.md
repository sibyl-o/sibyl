# Dashboard Re-Examination — 2026-05-14

Third dashboard audit pass for the Sibyl prediction-market trading system. Builds on (does not repeat) `docs/audits/dashboard_2026-05-02/` and `docs/audits/2026-05-13/`.

## Read this first

**[00-summary.md](00-summary.md)** — top 5 findings, gap matrix, P0/P1/P2 action list, what's verified OK.

## Sub-deliverables

| # | File | Workstream | Headline |
|---|---|---|---|
| 01 | [01-postmortem-action-status.md](01-postmortem-action-status.md) | W1 | 14 postmortem actions: 8 LANDED / 1 PARTIAL / 5 MISSING. P0-3 (ibgateway Restart) still wrong. P1-7 wrote but didn't join. |
| 02 | [02-halt-panel-split-brain.md](02-halt-panel-split-brain.md) | W2 | `list_active_halts` doesn't query `sibyl_events`. Fix: LEFT JOIN latest `trip` per domain, ~50 LOC, 1 file. |
| 03 | [03-pr-sweep-since-may13.md](03-pr-sweep-since-may13.md) | W3 | 12 PRs reviewed. 0 new routes, 1 modified. Traceability wave (#71/#73/#78) closes write side; read side gap remains. |
| 04 | [04-new-surface-cicd-settings.md](04-new-surface-cicd-settings.md) | W4 | `cicd.html` clean. `settings.html` has stored-XSS via `StatCard.render.delta` writing `innerHTML` with operator-typed audit-trail reason. |
| 05 | [05-integration-tests-status.md](05-integration-tests-status.md) | W5 | 223 tests, 14 FAIL + 11 ERROR — all test-vs-code drift, not SUT bugs. PR #69's executable audit is silently broken. |
| 06 | [06-doc-drift-recheck.md](06-doc-drift-recheck.md) | W6 | 15 items: 4 HOLDS / 3 PARTIAL / 3 STILL BROKEN / 1 SUPERSEDED / 4 NEW DRIFT. CLAUDE.md stats wrong on 8/10 dimensions. |
| 07 | [07-live-state-anchor.md](07-live-state-anchor.md) | W7 | 23 sanitized snapshots from gmk. IBKR + freshness recovered; halts unchanged (same 4-domain latch as May 13). |

## Snapshots

Live JSON evidence at [`./snapshots/`](snapshots/) — 18 API responses + 2 on-disk JSONs + 3 systemctl status dumps, all sanitized.

## Top 5 priorities

1. **P0** — Halt panel read-path join (`decision_support.py:177` LEFT JOIN `sibyl_events`) — fixes 4 latched halts on production today
2. **P0** — `deploy/systemd/ibgateway.service:26` `Restart=on-failure` → `Restart=always` — prevents the next 9.5h IB outage
3. **P0** — `stat-card.js:32-42` escape `delta` — closes stored-XSS in settings page operator workflow
4. **P1** — Fix 25 broken integration tests so the executable audit actually runs
5. **P2** — `scripts/sync_stats.py` to keep CLAUDE.md stats accurate

## How this audit was conducted

8 parallel workstreams (W1–W7 investigators + W8 synthesis) dispatched via the Agent tool. Each workstream produced one report. The synthesis (00-summary.md + this index) was written from the workstream reports without re-reading raw evidence. Workstream agent IDs are recorded in session log for traceability.

- **Plan**: `/Users/dro/.claude/plans/vast-sniffing-hickey.md`
- **Live anchor**: gmk, 2026-05-14 17:41 UTC
- **Audit window**: commits `376f3ce5..HEAD` (12 PRs)
