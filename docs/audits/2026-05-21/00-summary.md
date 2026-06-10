# Dashboard Audit — 2026-05-21 — Summary

**Audit window**: 2026-05-21, single-session bootstrap audit.
**Predecessors**: `docs/audits/dashboard_2026-05-02/` + `docs/audits/2026-05-13/` + `docs/audits/2026-05-14/`.
**Live anchor**: gmk, 2026-05-21 17:30 UTC; snapshots at `./snapshots/`.
**Plan**: `.serena/memories/plans/2026-05-21_dashboard-audit-bootstrap.md`.

## Headline

**One new P0, one new P1, six stale-TODOs closed by inspection, no regressions in dashboard data flow.**

- 🚨 **P0 — re-trip loop still firing**: `paper-crypto.service` and `paper-nhl.service` are on consecutive-critical-reconciliation rounds 14 and 7 respectively (today). PR #123 closed the *halt-panel surfacing* bug but did NOT stop the underlying reconciliation re-trip. MLB (different code path) is clean. **`reconciliation_escalation` halts re-fire every hour.** *(RESOLVED 2026-06-06: false-positive escalation class — fixed by #668 auto-clear + #806 trigger_reason checkpoint persistence; see postmortem action item 6 + `2026-05-14/01-postmortem-action-status.md` §P1-6.)*
- ⚠️ **P1 — fleet-wide `${err}` XSS sweep needed**: PR #141 protected `StatCard.render` (5 fields) but **20 sites in 11 pages** still interpolate raw `${err}` into `innerHTML`. The audit principle "all innerHTML interpolation escapes" was applied to one widget, not fleet-wide as PR #141 claimed.
- ⚠️ **P1 — `trace_id` missing on recon-escalation trips**: MLB `daily_loss` halt has `trace_id` populated; crypto + nhl `reconciliation_escalation` halts have `trace_id=null`. Two code paths, inconsistent propagation.
- ⚠️ **P1 — `sibyl-paper-futures.service` alive but inactive**: 2d 19h uptime, hourly CLEAN reconciliations, zero scan/signal/edge/bar/TSMOM activity. Confirmed the 2026-05-20 finding.
- ✅ **6 stale TODOs reduce to inspection-closes**: P2-9 (IBKR auto-restart), P2-11 (claude smoke), P2-12 (outage_snapshot.sh), P2-13 (zombie_check.sh), T3-1+T3-2 linters, T4-1 paper_soak panel — all shipped, bookkeeping out of date.

## Top 5 findings by leverage

| # | Finding | Severity | Workstream | Anchor |
|---|---|---|---|---|
| 1 | **Reconciliation re-trip loop unfixed** — crypto consecutive=14, nhl consecutive=7 today. Counter never resets after kill switch trips. *(RESOLVED 2026-06-06 via #668 + #806.)* | **P0** | T1-2 | `01-tier1-verifications.md` §2 |
| 2 | **Fleet-wide `${err}` XSS surface** — 20 unescaped innerHTML interpolations across 11 portal pages. PR #141 only fixed StatCard.render. | **P1** | T1-1 | `01-tier1-verifications.md` §1 |
| 3 | **trace_id propagation gap** — `reconciliation_escalation` halts have null trace_id; `daily_loss` has it. | **P1** | T1-2 | `01-tier1-verifications.md` §2 |
| 4 | **`sibyl-paper-futures.service` zero-rows — ROOT CAUSE: `TSMOMStrategy.generate_signals()` never called.** The ADR-003 "Phase 1 chunk D.5 wiring" referenced in `tsmom_strategy.py:155` never landed. ~30-50 LOC fix in LiveTrader._cycle(). | **P2** | T2-3 | `02-tier2-3-4-collapsed.md` §T2-3 |
| 5 | **TODOS.md stale on 6 closed items** — bookkeeping drift; P2-9/11/12/13 + T3-1/3-2 + T4-1 all shipped without TODOS update. | **P3** | T2-1 / T3 / T4 | `02-tier2-3-4-collapsed.md` |

## What this audit verified is OK (don't re-check)

- **Halt panel read path** (PRs #89/#92/#93): joins `sibyl_events` correctly; `reason`, `layer`, `halted_at`, `threshold`, `current_value`, `exceeded_pct`, `recovery_checklist` all populated
- **OpenAPI drift gate** (PR #140): `--strict-added` in CI; `portal_openapi.yaml` current
- **C4 30-day soak counter** (PR #123): 0 `kill_switch_trip` events since 2026-05-16 (day 5/30)
- **9-event-type AuditTrail wiring** (PR #78): 3 of 9 types observable in current production; the other 6 are absent because the system isn't generating orders/fills/halts/overrides right now (paper traders halted on recon-escalation), not because wiring broke
- **Festina source freshness** (multiple PRs): all 10 sources writing within their declared cadence
- **OCaml festina writers** (PRs #160/#162): vol_term, vrp, stress_headroom all 9h fresh
- **`sibyl_events` table schema/use**: all halts have correct reason mapping; threshold/value/exceeded_pct populated

## What's deferred to follow-up sessions

1. **Re-trip loop root cause** — needs reconciliation discrepancy detail inspection. New task #10 in audit task list.
2. **Fleet-wide `${err}` sweep** — mechanical PR, ~30 sites. New task #11.
3. **`trace_id` recon-escalation propagation** — small fix. New task #12.
4. **paper-futures inactive debug** — open `configs/paper_futures.toml`, inspect TSMOM warm-up, check scanner wiring.
5. **TODOS.md bookkeeping sync** — mark 6 stale items shipped.
6. **P2-14 paper-trader pwd validation** — unconfirmed; grep `ExecStart=` across `sibyl-paper-*` units.
7. **`Timezone=` warning in festina-uw-scoring.timer** — 1-line cosmetic fix.

## Pattern observations worth carrying forward

1. **Bookkeeping drift on closed TODOs is a recurring failure mode.** Six items closed since 2026-05-14 audit, none updated in TODOS.md. The auditor's first move should be `grep -l "scripts/zombie_check" ./scripts/` to disprove the "MISSING in code" claim before re-scoping.

2. **"Fix landed" ≠ "behavior closed".** PR #123 fixed *halt-panel surfacing*; the underlying *re-trip loop* still fires hourly. Audit verification needs to reach the runtime behavior, not just confirm the diff merged. The 2026-05-14 audit caught the same pattern (PR #71 wrote events but didn't connect read). This is now a **5th occurrence** of the write-path-only-fix-claimed-as-feature-complete pattern.

3. **Tier 3 collapse**: the C13-candidate linters (`check_observability_pairs.py` + `check_test_api_drift.py`) were ALREADY shipped and wired into CI. The "scope-only" tier in the bootstrap plan was overcautious — they're real artifacts and need verification, not scoping.

4. **Worktree base ≠ origin/main**: my worktree was created off local `main` which lagged origin/main by 7 commits. Several "in flight" items (festina fundamentals fallback #296, OCaml covered-call shadow #295) sit ahead of my base. For audit purposes the divergence is benign; for any FIX PR I open from this worktree, rebase to origin/main first.

## Deliverables

| Artifact | Path |
|---|---|
| This summary | `docs/audits/2026-05-21/00-summary.md` |
| Tier 1 verifications (XSS + halt + OpenAPI + C4 + audit-trail) | `docs/audits/2026-05-21/01-tier1-verifications.md` |
| Tier 2/3/4 collapsed (postmortem + festina + ibkr-recon + linters + paper_soak) | `docs/audits/2026-05-21/02-tier2-3-4-collapsed.md` |
| Live anchor snapshots | `docs/audits/2026-05-21/snapshots/` (3 files) |

## Audit task list state (at handoff)

| # | Task | Status |
|---|---|---|
| 1 | Verify P0-C XSS sweep | completed |
| 2 | Verify halt panel split-brain | completed |
| 3 | Verify OpenAPI drift gate | completed |
| 4 | Audit festina stale-data | in_progress (mostly closed) |
| 5 | P2-9/10/11/12 postmortem actions | (in 02-tier collapsed) |
| 6 | Obs-pairs linter scope | completed (already shipped) |
| 7 | Test-API-drift linter scope | completed (already shipped) |
| 8 | paper_soak panel | (already shipped — close on bookkeeping) |
| 9 | Cicd cross-ref | (no collision — close) |
| 10 | CRITICAL re-trip loop investigation | **pending** ← next session |
| 11 | Fleet-wide `${err}` XSS sweep | **pending** |
| 12 | trace_id recon-escalation | **pending** |

## Recommended next session sequencing

1. **Day 1 morning**: Task #10 (re-trip loop) — operator-facing, daily-firing, P0
2. **Day 1 afternoon**: Task #12 (trace_id) — small bundled with #10
3. **Day 2**: Task #11 (XSS sweep) + add the `${err}` linter
4. **Day 3**: T2-3 ibkr_reconciler debug + TODOS.md bookkeeping sync

No closeout PR from THIS session (audit-only deliverables). The audit's value is in the findings doc + the new tasks #10/#11/#12 it produces.
