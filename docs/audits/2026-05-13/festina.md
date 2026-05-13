# Section Audit: Festina (#festina)

**Template:** `src/sibyl/monitoring/static/portal/pages/festina.html`
**Purpose:** ADR-002 Festina operating mode — weekly convictions, IC tracking, source weights, revalidation
**Sidebar key:** `g f` · sidebar position 8

Festina has the most thoughtful logging story in the codebase: dedicated PG tables, explicit run IDs, source-weight stats, revalidation verdicts. It's also the only thing emitting events into `sibyl_events` via the cross_domain channel (2 events in last 7 days).

---

## Panels

| Panel | API endpoint | Backing data | Current state |
|---|---|---|---|
| Stat strip (last run / tickers / next run / staleness) | `/api/portal/festina/details` | festina run cache (run_id/run_at/n_tickers/n_sources) + staleness probe | populated (4.1 KB) |
| Verdict distribution | `/api/portal/festina/details` (reads `verdict_distribution{}`) | verdict counts (HOLD/WATCH/TRIM/EXIT) | populated |
| Composite IC trend | `/api/portal/festina/details` (reads `composite_trend[]`) | `festina_composite_stats` table | may show "not yet populated" if young |
| Top HOLD / EXIT convictions | `/api/portal/festina/details` (reads `top_holds[]`, `top_exits[]`) | top 10 by composite score | populated |
| Top movers since last run | `/api/portal/festina/details` (reads `top_movers[]`, `prev_run_id`) | verdict delta | hidden when no prior run |
| Source weights | `/api/portal/festina/details` (reads `configured_weights[]`, `source_stats[]`) | weights YAML + empirical IC/IR over 90d | populated |
| Revalidation verdicts | `/api/festina/revalidations?limit=10` | `festina_revalidations` table | populated |

## Code path

- `api_portal_festina_details` (`portal_routes.py:2758`) — try/except + explicit `probe_error=True` field if staleness probe fails; `logger.warning` with detailed context
- `api_festina_revalidations` (`portal_routes.py:2973`) — try/except + error field in response if read fails

This is the PR #68 (`1fce3b4d`) site — `_safe_error(exc)` was added here specifically because the revalidations endpoint was silently 500-ing.

## Log emission

| Concern | Status |
|---|---|
| Festina run completion → `sibyl_events` | ✓ (channel=`cross_domain`, event_type=`festina.run_completed`) — 2 events in last 7d, 1 today |
| Festina run details → `festina_runs` PG table | ✓ |
| Source-weight stats over 90d | ✓ in `festina_source_stats` |
| Revalidation verdicts → `festina_revalidations` table | ✓ |
| Trace-ID on Festina events | ✗ — `sibyl_events` payload for festina has no trace_id |
| Audit trail entries for Festina actions | ✗ — Festina ADR says "every invocation leaves an audit trail" but writes go to its own tables, not `data/audit/trading_audit.jsonl` |

## Gaps specific to Festina

1. **The ADR-002 "audit trail" promise points at a different store than the Audit page reads.** Festina's invocation history lives in `festina_runs` and `sibyl_events` (`channel=cross_domain`). The `/audit` page reads `trading_audit.jsonl`. Two separate "audit trails" — the doc and the navigation conflict.
2. **Staleness probe surfaces `probe_error=True` correctly** — this is a *good* pattern, replicate elsewhere. The page renders "can't verify staleness" rather than silently lying. PR #68's `_safe_error` pattern complements this.
3. **`festina_composite_stats` may be empty for new Festina runs** — the panel renders "not yet populated" which is honest. But there's no indication of *how many runs until populated*. Operator can't predict.
4. **No alert if Festina run is overdue.** Festina is weekly. If the runner unit is broken (no equivalent of the supervisor-watch TypeError) and a run is missed, the dashboard shows the last (stale) run with `next_run` decreasingly relevant. No "Festina was supposed to run yesterday and didn't" surfacing.
5. **Source-weight `source_stats[]` lookback is 90 days.** A source that started emitting <90 days ago has empirical stats but with low N. Panel doesn't expose the N — operator can't tell which empirical weights are statistically meaningful.

## Recommendations (scoped to Festina)

- **R-FEST-1 (P1).** Add a `festina_run_overdue` heartbeat: if `now - last_run_at > weekly_cadence + grace`, emit an alert and show a red banner. Currently a silent miss looks like a calm week.
- **R-FEST-2 (P2).** Source weights panel: expose `n_observations` per source so operator can distinguish "low IR because the source is noisy" from "low IR because we have 12 samples."
- **R-FEST-3 (P2).** When R-P1-1 (trace_id in SettlementEvent) ships: include trace_id in the Festina run's composite IC computation so the panel can drill from "this composite score" → "the underlying signals that contributed."
- **R-FEST-4 (P3).** Reconcile ADR-002's "audit trail" phrasing with reality — either route Festina events into `trading_audit.jsonl` *too* (as `SIGNAL`/`OPERATOR_OVERRIDE`/new type), or update the ADR to point at the Festina tables.

## Cross-link

- Festina is the only producer (other than settlements) writing to `sibyl_events` (`channel=cross_domain`). This is the existence proof that the PG event bus *works* for cross-process delivery — confirms the missing kill-switch publish path is a wiring gap, not a substrate problem.
