# Section Audit: Audit (#audit)

**Template:** `src/sibyl/monitoring/static/portal/pages/audit.html`
**Purpose:** Audit-trail browser — query `data/audit/trading_audit.jsonl` by filters
**Sidebar key:** `g a` · sidebar position 6

The most ironic finding in this whole audit: the **Audit page** is fed by an audit trail that contains only one of the nine event types it was designed to support.

---

## Panels

| Panel | API endpoint | Backing data | Current state |
|---|---|---|---|
| Filter form | (none — client-side) | event_type / strategy / contract / time range / overrides_only / limit | n/a |
| Audit events table | `/api/audit-trail?<filters>&limit=500` | append-only `data/audit/trading_audit.jsonl` (read via DuckDB or JSONL parser) | 6.5 KB for limit=20 |
| Stat strip (total / kinds / overrides / kills / rejects) | derived from returned rows | event_type + reason aggregates | most cells show 0 (only OPERATOR_OVERRIDE has data) |

## Code path

- `api_audit_trail` (`portal_routes.py:1388`) — try/except → renders `page-error` on fail; supports filters for `event_type, strategy, contract, start, end, overrides_only, limit`
- Backing file: `data/audit/trading_audit.jsonl` — fsync per write, append-only, no deletion

## Log emission

| Concern | Status |
|---|---|
| Audit page read logs | silent on success (by design) |
| Audit page read logs on failure | ✓ (`logger.warning`) |
| Audit JSONL write integrity | ✓ (fsync per write per `audit_trail.py`) |
| Audit JSONL append-only verified | ⚠️ — not asserted by a current test as far as this audit found |

## Gaps specific to Audit

1. **The most load-bearing gap in this entire audit lives here.** `audit_trail.py` defines 9 event types: `SIGNAL`, `RISK_CHECK`, `ORDER_SENT`, `ORDER_FILL`, `ORDER_REJECTED`, `SETTLEMENT`, `KILL_SWITCH`, `OPERATOR_OVERRIDE`, `MARKET_SNAPSHOT`. On gmk the file has 3,192 rows, **all of them OPERATOR_OVERRIDE**. The other 8 event types have *zero* call sites that write them. The Audit page's filters (event_type chips) are aspirational, not functional.
2. **Stat-strip cells like "kills" and "rejects" are perpetually 0** because the writers for those types don't exist. The page renders fine, but visually it implies "no kill switch trips this period" when reality is "no kill switch trips ever recorded here, by design or by neglect."
3. **CLAUDE.md says "8 audit event types"** — code defines 9. The doc-vs-code drift makes it harder to determine which were *intended* to be written. Was `MARKET_SNAPSHOT` added recently and not yet wired, or always aspirational?
4. **Auto-actions panel on ChatOps reads from this same JSONL** filtered for `OPERATOR_OVERRIDE` with `actor=auto:*`. So the auto-action panel is the ONLY consumer of these rows other than the Audit page. If `auto:*` rows are also rare, the panel is empty.
5. **The Festina ADR says "every invocation leaves an audit trail" — but Festina runs do not write here.** They write to a separate `festina_runs` table and to `sibyl_events` (channel=cross_domain, event_type=festina.run_completed). Different audit trail than `trading_audit.jsonl`.

## Recommendations (scoped to Audit)

- **R-AUDIT-1 (P0, same as top-level R-P0-1 + R-P1-3).** Wire the missing 8 event types or remove them from `audit_trail.py`. Specifically:
  - `KILL_SWITCH`: must be wired in `KillSwitch._trigger()` (also closes postmortem P1 §7).
  - `SIGNAL`, `RISK_CHECK`, `ORDER_*`, `SETTLEMENT`: should mirror events already going to `trades.jsonl` but with the audit fsync guarantee; consider whether double-writing is desired or if `trades.jsonl` is sufficient and these audit types should be removed.
  - `MARKET_SNAPSHOT`: TBD — what was the original intent?
- **R-AUDIT-2 (P1).** Add an integration test asserting the audit JSONL is *append-only* (no record ever modified or removed). A diff against a recent backup or a hash-chain check would suffice.
- **R-AUDIT-3 (P2).** The Audit page should display *which event types are wired* alongside the filter chips (greyed-out types with "0 events ever recorded" tooltip). Right now the operator has no way to know that selecting `event_type=KILL_SWITCH` will always return 0 results.
- **R-AUDIT-4 (P2).** Document the relationship between `data/audit/trading_audit.jsonl` and `sibyl_events` (PG) and `festina_runs` (PG) — three "audit trails" with different schemas and different writer populations. Currently it's tribal knowledge.

## Cross-link

- Top-level audit §3 row #10 BROKEN: "Every actuating action writes audit log" is contradicted here.
- All other section sub-docs reference the audit-trail JSONL — fixing this fixes their downstream gaps in one stroke.
