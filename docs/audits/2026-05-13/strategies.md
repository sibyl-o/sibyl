# Section Audit: Strategies (#strategies)

**Template:** `src/sibyl/monitoring/static/portal/pages/strategies.html`
**Purpose:** Per-strategy attribution, halt/resume controls
**Sidebar key:** `g s` · sidebar position 2

---

## Panels

| Panel | API endpoint | Backing data | Current state |
|---|---|---|---|
| Stat strip (Total / Armed / Fills / PnL) | `/api/strategies` | `StrategyPnL.to_dict()` from `strategy_attribution.py` | populated (4.4 KB) |
| All strategies table | `/api/strategies` | same | populated |
| Halt strategy action | POST `/api/portal/halt-strategy` | writes audit-trail row + kill-switch state | actuating |
| Resume strategy action | POST `/api/portal/clear-killswitch` | deletes kill-switch file + writes audit-trail row | actuating |

## Code path

- `get_strategies` (`ops_dashboard.py:2031`) — try/except + renders stat cards if data present
- `api_portal_halt_strategy` (`portal_routes.py:1464`) — try/except → `_safe_error(exc)` + `logger.exception("halt failed")`
- `api_portal_clear_killswitch` (`portal_routes.py:1510`) — try/except → `_safe_error(exc)` + `logger.exception("clear failed")`

Both POST handlers ALSO write to `data/audit/trading_audit.jsonl` as `OPERATOR_OVERRIDE` events. Verified by today's 14:08 UTC entries showing operator clears of Crypto/NHL/MLB halts.

## Log emission

| Concern | Status |
|---|---|
| Halt action logs to audit trail | ✓ (`OPERATOR_OVERRIDE` events confirmed in prod) |
| Resume action logs to audit trail | ✓ (3 rows confirmed today 14:08:59 UTC) |
| Trace-ID on actions | ✗ — operator actions are not bound under a trace_id contextvar; only LiveTrader cycles are |
| journald visibility | ✓ via dashboard service |
| Writes propagate to PG `sibyl_events` | ✗ — audit trail and `sibyl_events` are two separate streams; operator overrides only go to JSONL |

## Gaps specific to Strategies

1. **No "halt history" panel.** Currently the operator can take halt/resume actions but the section doesn't show *who halted this strategy last* and *when*. That information is in the audit trail JSONL but no UI on this page surfaces it. Operators have to query `/api/audit-trail?event_type=OPERATOR_OVERRIDE&strategy=Crypto` manually.
2. **Strategy → trace_id link is missing.** Strategies emit signals which carry trace_ids, but a strategy's *halt event* has no link to the signals that led to the halt. Even if the audit-trail row included `recent_trace_ids: [...]` (last few signals from this strategy), forensics would be easier.
3. **Per-strategy "auto-halts vs operator-halts" is muddled.** Because automatic kill-switch trips don't write to the audit trail and don't write to `sibyl_events`, the only halt-related events on record are *operator overrides*. From the audit data alone, every halt looks operator-driven.

## Recommendations (scoped to Strategies)

- **R-STRAT-1 (P1).** Add a "Recent halt/resume actions" panel on this page reading `/api/audit-trail?event_type=OPERATOR_OVERRIDE&limit=20`. Two clicks to investigate what changed in the last hour.
- **R-STRAT-2 (P2).** When recording an `OPERATOR_OVERRIDE` for a halt, capture the last N trace_ids from that strategy's signals (read from `trades.jsonl`). Stored in the `context` field. Enables `sibyl logs trace <id>` to retrieve the originating signal chain for a halted strategy.
- **R-STRAT-3 (P2).** After top-level R-P0-1 (KillSwitch → sibyl_events) ships: distinguish auto vs operator halts visually on the strategies table (`source: auto` vs `source: operator`).
