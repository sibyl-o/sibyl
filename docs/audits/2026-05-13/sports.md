# Section Audit: Sports (#sports)

**Template:** `src/sibyl/monitoring/static/portal/pages/sports.html`
**Purpose:** Per-domain (NHL / MLB / NFL) Kalshi opportunity snapshot
**Sidebar key:** `g t` · sidebar position S

---

## Panels

| Panel | API endpoint | Backing data | Current state |
|---|---|---|---|
| Per-domain tables (NHL / MLB / NFL) | `/api/portal/opportunities/snapshot` | cached snapshot of Kalshi opportunities (yes_ask_cents, reference_prob, model_prob, edge, open_interest) | 107 KB response — populated |
| Refresh button (global or per-domain) | POST `/api/portal/opportunities/refresh[?domain=X]` | re-fetches Kalshi snapshot live | actuating |
| T-XX countdown timer | client-side (no API call) | n/a | n/a |

## Code path

- `api_portal_opportunities_snapshot` (`portal_routes.py:3376`) — try/except + renders error message on fail
- `api_portal_opportunities_refresh` (`portal_routes.py:3402`) — try/except + fallback to cached snapshot on error
- 30-second poll interval for full refresh; T-XX timer updates locally

## Log emission

| Concern | Status |
|---|---|
| Refresh action logs to audit trail | ⚠️ — not verified in this pass; not visible in `OPERATOR_OVERRIDE` rows since it's a read-state refresh, not an action |
| Snapshot fetch failures | ✓ — `logger.warning` with sanitized exc |
| Dedup hygiene | reflected in the snapshot but not surfaced as a metric on the panel |
| Trace-ID | N/A — read-state |

## Gaps specific to Sports

1. **Dedup correctness is invisible.** Per CLAUDE.md the dashboard's Kalshi binary-event dedup is critical — `NO on Team A` ≡ `YES on Team B`, taking both doubles exposure. The dedup happens in `dedupe_binary_pairs` (scanner-level) + `dedupe_contract_ids_by_event` (defense-in-depth). The Sports page does not surface "N raw → M deduped" counts. If dedup breaks (regression in `contract_generator.py`), operators see *more opportunities*, which looks like an improvement, not a bug.
2. **Sports scanners emit BOTH sides** per CLAUDE.md note: "NHL/MLB/NFL market scanners currently emit signals for both teams per game." The defense-in-depth dedup is in `factory.py`. The Sports page reads the *deduped* snapshot. But ad-hoc CLI scanners bypass this — there's no warning surface for "scanner bypass detected."
3. **No PnL attribution by Sports domain on this page.** The Risk page shows domain exposure ($35 NHL / $315 MLB) but the Sports page shows live opportunities without telling the operator how much they've already deployed per domain.
4. **Refresh button is not rate-limited.** A button mash could cause Kalshi API thrash. Not a logging issue, but the side-effect would be invisible to logging because the refresh handler doesn't write to the audit trail.

## Recommendations (scoped to Sports)

- **R-SPORTS-1 (P1).** Surface dedup counts ("N raw Kalshi contracts → M after dedup") on each per-domain table header. A regression in dedup is invisible today.
- **R-SPORTS-2 (P2).** Show per-domain "current exposure" cell pulled from `/api/risk-report` `domain_exposure{}` so operators see "I have $35 in NHL already" before adding more.
- **R-SPORTS-3 (P2).** Log refresh actions to the audit trail as a new event type (`MARKET_SNAPSHOT_REFRESH`) — would also exercise one of the currently-unused 8 audit event types (R-AUDIT-1).
- **R-SPORTS-4 (P2).** Rate-limit the refresh button to ≥10s between clicks (client-side) and log throttled clicks server-side.

## Cross-link

- `.claude/rules/kalshi-betting.md` documents the correlated-bet trap — this page is the last UI surface before the operator could fall into it. Surfacing dedup counts here closes that loop.
