# W3 — PR diff sweep #70 → #81 (since 2026-05-13 audit anchor)

**Anchor**: `376f3ce5` — `postmortem: 2026-05-13 multi-domain outage + integration test backbone (#69)`
**Range**: `git log 376f3ce5..HEAD` at audit time = **14 commits / 14 PRs** (#70-#82 + one follow-up). Scope is the 12 PRs the audit plan called out (#70–#81); PRs #82 and `4979c70f` post-date the audit's PR window and are noted only briefly at the tail.

## 1. Summary

12 PRs scanned. Categorization:

- **5 dashboard-relevant** (#71, #73, #75, #78, #80) — KillSwitch traceability wave (#71+#73+#75), audit-trail wiring (#78), per-ticker freshness canary fix (#80).
- **2 risk hierarchy** (#71, #73, #81) — KillSwitch persistence + per-(contract,layer) rejection cooldown.
- **1 docs-only** (#76) — CLAUDE.md / monitoring README drift fixes.
- **2 ingest/ops** (#70, #72) — sibyl-ingest-crypto-intraday `--source` flag + crypto asyncio loop reuse.
- **3 CI infra** (#74, #77, #79) — per-runner cache scoping, 8-runner pool checked into deploy/, test flake kills.

**Headline**: PRs #71+#73+#75 are the load-bearing wave for the postmortem's P1 §7 (KillSwitch → `sibyl_events`). PR #71 wired the writes; PR #73 wired the *constructor* path so the writes actually run in production paper traders; PR #75 removed the interim banner. PR #78 wired `AuditTrail` onto `LiveTrader` (closes audit TODO #16). **Zero new `/api/*` routes** were added; one HTML banner was added and then removed in the same wave; existing routes were not modified in shape (only data-source mtime computation in PR #80).

The OpenAPI drift detector flags 8 routes present in live code but absent from `docs/api/portal_openapi.yaml` — **all 8 predate the audit anchor**, none are newly drifted by these 12 PRs.

---

## 2. Per-PR table

| PR | Commit | One-line | Dashboard relevance | Category |
|----|--------|----------|---------------------|----------|
| #70 | `44107d38` | tier-1 ops fixes: crypto-intraday `--source` flag, claude OAuth 401 marker | LOW | ops/ingest |
| #71 | `bcdc3f76` | KillSwitch trips + Settlement `trace_id` → event substrate | **HIGH** | risk + audit + 1 banner |
| #72 | `e161c6bb` | single `asyncio.run` for crypto ohlcv/ohlcv_5m all 4 assets | NONE | ingest |
| #73 | `f9e5ff19` | thread event_bus + audit_trail + domain → KillSwitch via factory/RiskManager | **HIGH** | risk-constructor wiring |
| #74 | `87493eeb` | scope venv/mypy/pytest/opam/dune caches per-runner | NONE | CI infra |
| #75 | `43696451` | remove R-LIVE-1 risk-gates banner (wiring verified e2e) | MED | dashboard UI |
| #76 | `d9762cf7` | CLAUDE.md port 5433→5432 + 8→9 audit types; README trace-ID claim | LOW | docs |
| #77 | `fae482ce` | persist 8-runner gh-runner pool + bootstrap script | NONE | CI infra |
| #78 | `e74e11d3` | wire `AuditTrail` onto LiveTrader + nightly rotation timer | **HIGH** | audit-trail constructor wiring |
| #79 | `6bf71ea1` | kill 2 CI flakes: ws_reboot timing + auth `_key_table` leak | NONE | tests |
| #80 | `77124a12` | per-ticker canary `AAPL.parquet` → newest-sibling mtime | **MED** | dashboard freshness |
| #81 | `516d4f5e` | per-(contract,layer) signal rejection cooldown + economics Kelly 0.20→0.10 | MED | risk + config |

Tail (post-PR-window, advisory):

| PR | Commit | Note |
|----|--------|------|
| #82 | `5b023c67` | `.last_check` sidecar decouples ingest-verification from data freshness — extends PR #80 |
| —  | `4979c70f` | extend `.last_check` to 11 sparse equities sources (follow-up to #82) |

---

## 3. New `/api/*` routes

**None.** No new FastAPI route declarations landed in `src/sibyl/monitoring/portal_routes.py` or `ops_dashboard.py` in the PR window. Confirmed by:

```
git log 376f3ce5..HEAD --oneline -- src/sibyl/monitoring/portal_routes.py
        # (empty — no commits)
git log 376f3ce5..HEAD --oneline -- src/sibyl/monitoring/ops_dashboard.py
77124a12 fix(dashboard): per-ticker canary AAPL.parquet → newest-sibling mtime (#80)
```

---

## 4. Modified existing routes

| Route | Handler | Change | Risk implication |
|-------|---------|--------|------------------|
| `/api/data-freshness` (data-source path resolver) | `src/sibyl/monitoring/ops_dashboard.py:1306-1326` (DashboardDataReader `_data_freshness`) | When canary file ends in `AAPL.parquet`, compute `mtime = max(siblings' mtime)`. `last_updated` now reflects newest sibling. Backwards-compatible for single-file paths. | LOW — accuracy improvement; opens a false-negative window if every ticker except one is fresh and the panel reports green from one stale ticker's neighbors. Acceptable per PR's stated rationale. |

No handler-shape, no auth changes, no response-schema breaks.

---

## 5. Security boundary changes

**None directly.** Of note:

- PR #79 (`tests/unit/monitoring/conftest.py`) adds an autouse fixture that clears `sibyl.monitoring.auth._key_table` after every monitoring unit test, and pairs it with root conftest's `SIBYL_AUTH_DISABLED=1`. This is **test-scope only** — does not change production auth fail-closed defaults (the May 2 audit verified those still hold). It does prevent the 401-flake that masked real auth assertions; net positive for the integration backbone.
- PR #75 removed an informational banner from `live.html`. The banner had no auth implications; it was a recovery checklist pointer.

CSP, Bearer, X-API-Key, CORS, fail-closed defaults: **unchanged**.

---

## 6. New `sibyl_events` event_types

PR #71 introduced **one new channel/event_type pair**:

| Channel | Event type | Source | Payload fields |
|---------|------------|--------|----------------|
| `kill_switch` | `trip` | `PgEventBus.publish_kill_switch` (`pg_event_bus.py:164-204`), called from `KillSwitch._persist_trip` (`risk/kill_switch.py:600-675`) | `reason`, `value`, `threshold`, `equity_at_trigger_cents`, `peak_equity_cents`, `positions_open`, `orders_open`, `domain`, optional `trace_id` |

PR #71 also added **optional `trace_id` to `SettlementEvent`** — surfaces in the existing `settlement` event_type's payload. Legacy rows without `trace_id` deserialize cleanly (default `None`); no migration. See `pg_event_bus.py:503-548` (`_serialize_settlement` / `_deserialize_settlement`) and `settlement_bus.py:37-56`.

**Verified live (per audit plan live-anchor snapshot):** `SELECT event_type, count(*) FROM sibyl_events WHERE created_at > now() - '7 days' GROUP BY 1` returns `settlement: 77`, `trip: 5`, `festina.run_completed: 1` on gmk. PR #71 emits as designed.

---

## 7. OpenAPI drift

`scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard --factory _bg_app_factory`:

```
declared endpoints: 66
actual endpoints:   74

+ ADDED (live but missing from declared spec) (8)
  GET  /api/broker/ibkr/status                src/sibyl/monitoring/ops_dashboard.py
  GET  /api/festina/revalidations             src/sibyl/monitoring/ops_dashboard.py
  GET  /api/portal/cicd                       src/sibyl/monitoring/portal_routes.py
  GET  /api/portal/listener-health            src/sibyl/monitoring/portal_routes.py
  GET  /api/portal/opportunities/snapshot     src/sibyl/monitoring/portal_routes.py
  GET  /api/portal/positions/ledger           src/sibyl/monitoring/portal_routes.py
  GET  /api/portal/risk/series                src/sibyl/monitoring/portal_routes.py
  POST /api/portal/opportunities/refresh      src/sibyl/monitoring/portal_routes.py
```

**Important**: `git diff 376f3ce5..HEAD -- docs/api/portal_openapi.yaml` is **empty** — no spec changes in the PR window. The 8 drifted routes were added in earlier work (verified by `git log -S "api/portal/cicd"` pointing to `a09c0473` — Phase L.11 dashboard hardening, and `-S "api/portal/listener-health"` pointing to `95434254` — Phase L.9). So drift is **pre-existing baseline**, not regression from these 12 PRs. The OpenAPI YAML has *not* been kept current since at least the late-April dashboard rebuild phase — flag for W8 as a separate doc-drift item.

---

## 8. Risk hierarchy + Audit trail changes — narrative

### PR #71 (`bcdc3f76`) — KillSwitch persistence + Settlement `trace_id`

Two surgical changes inside the risk substrate:

**(a) `KillSwitch.__init__` gains 3 optional kwargs**: `event_bus`, `audit_trail`, `domain` — plus `set_event_bus()` / `set_audit_trail()` setters for late binding (`risk/kill_switch.py:131-178`). The trip path (`_trigger`) now calls a new `_persist_trip` helper that writes to **two stores** defensively (each in its own try/except so a single layer's failure doesn't lose the other):

  1. `AuditTrail.log_kill_switch(...)` → JSONL `data/audit/trading_audit.jsonl`. `log_kill_switch` itself was extended in `monitoring/audit_trail.py:250-296` to emit a **dual record**: the dedicated `KILL_SWITCH` event AND a companion `RISK_CHECK` row with `layer="KillSwitch", approved=False` — the panel filters on `event_type=RISK_CHECK`, so without the companion record, automatic trips would remain invisible on the operator dashboard. This is the dashboard-half of audit R-P0-1.
  2. `PgEventBus.publish_kill_switch(...)` → PG `sibyl_events` row with `channel="kill_switch", event_type="trip"` (`learning/pg_event_bus.py:164-204`). Includes `trace_id` from `structlog.contextvars` when present. Closes the cross-process observability half.

**(b) `SettlementEvent` gains optional `trace_id: str | None = None`** (`learning/settlement_bus.py:37-56`). `LiveTrader._handle_fill_settle` now reads `structlog.contextvars["trace_id"]` and threads it through:

```python
# live_trader.py:1663-1696
settlement_trace_id: str | None = None
try:
    import structlog.contextvars
    _ctx = structlog.contextvars.get_contextvars()
    _tid = _ctx.get("trace_id")
    if isinstance(_tid, str):
        settlement_trace_id = _tid
except Exception:
    pass
self._settlement_bus.publish(SettlementEvent(..., trace_id=settlement_trace_id))
```

This closes the audit's "trace_id drops at the PG event bus seam" finding.

### PR #73 (`f9e5ff19`) — constructor wiring

PR #71 shipped the **plumbing** for persistence but did **not** wire it through `factory.create_risk_manager` or `factory.create_live_trader`, leaving the production paper traders' `KillSwitch` instances constructed without `event_bus` / `audit_trail`. PR #73 is the operational follow-up:

```
factory.build_full_trader
  → create_risk_manager(..., event_bus=settlement_bus, audit_trail=..., domain=primary_domain)
    → RiskManager(..., event_bus=..., audit_trail=..., domain=...)
      → KillSwitch(..., event_bus=..., audit_trail=..., domain=...)
```

`RiskManager.__init__` gains the three optional kwargs (`risk/risk_manager.py:152-219`) and forwards them at `KillSwitch` construction. `factory.create_live_trader` (`cli/factory.py:2090-2122`) duck-checks `hasattr(settlement_bus, "publish_kill_switch")` before wiring — when the in-memory `SettlementBus` is used (PG opt-out), only the audit-JSONL half lights up. `primary_domain = domain_names[0]` — paper traders are 1-to-1 per domain so this attributes trips correctly. Unit test pins the kwarg threading (`test_event_bus_audit_trail_domain_threaded_to_kill_switch`).

### PR #75 (`43696451`) — banner removal

Removes 12 lines of warning banner from `live.html`. Trip-history wiring verified end-to-end on gmk per the commit's evidence block (audit JSONL row + PG `sibyl_events` row + `/api/portal/risk-gates` panel showing `currently_tripped=true, last_trip_ts=2026-05-13T23:54:36`). The panel itself was already wired for the data — the banner was an interim disclaimer.

### PR #78 (`e74e11d3`) — `AuditTrail` onto `LiveTrader`

The 2026-05-13 audit flagged "8 of 9 audit event types never written" on gmk. PR #78 found the **misdiagnosis**: `live_trader.py` has 9 distinct `self._audit.log_*` call sites for SIGNAL / RISK_CHECK / ORDER_SENT / ORDER_FILL / ORDER_REJECTED / SETTLEMENT / KILL_SWITCH / MARKET_SNAPSHOT — all guarded by `if self._audit is not None`. The default `self._audit = None` in `__init__` plus nothing in `factory.py` ever assigning it = silent no-op everywhere except `OPERATOR_OVERRIDE` (which is logged via `portal_routes`' direct `AuditTrail.get_instance()` call, bypassing the trader entirely).

The fix is **4 lines** in `factory._wire_optional_modules` (`cli/factory.py:2362-2378`):

```python
try:
    from sibyl.monitoring.audit_trail import AuditTrail
    trader._audit = AuditTrail.get_instance()
    logger.info("AuditTrail wired onto LiveTrader (audit TODO #16)")
except Exception:
    logger.warning("AuditTrail wire failed; audit JSONL writes will skip", exc_info=True)
```

Plus a nightly rotation timer (`deploy/systemd-user/sibyl-audit-rotate.{service,timer}`, fires at 04:00 UTC, uses `scripts/rotate_audit_log.sh` which truncates with `> $LOG` to preserve the inode so writers' fds stay valid). Expected volume jump: 250 KB/day → ~3 MB/day → ~1 GB/yr uncompressed.

**Operator-action remaining**: after `git pull` + `sync_user_units.sh` on gmk, `systemctl --user enable --now sibyl-audit-rotate.timer` must be run once. Until then, the timer is checked in but inert. Flag as W7 verification item.

### PR #81 (`516d4f5e`) — rejection cooldown + economics Kelly

Two complementary changes in the risk-on-signal hot path:

**(a)** `configs/paper_economics.toml`: `kelly_fraction_cap 0.20 → 0.10` — reverts to prior half-Kelly value. PR-narrative root-cause: 1,250 of 1,351 `risk_breach` events over 3 days were the same economics signal repeatedly proposing $4,188 (~40% of NAV) when `group_kelly_cap` is $1,059 (10%). Note: existing 92% domain concentration cannot be fixed signal-side — needs operator decision (trim or raise cap).

**(b)** `live_trader.py:947-1003` — **per-(contract_id, layer) rejection cooldown**. After a `check_signal` rejection on a state-bound layer, cache `(contract_id, layer)` with expiry `time.monotonic() + 300s`. Next cycle: if the contract is in cache, short-circuit BEFORE `check_signal` / audit-trail / trades.jsonl — incrementing `_signals_skipped_cooldown` separately from `_signals_blocked`. Excluded layers: `kill_switch` (whole trader halted; no signals process) and `liquidity` (book moves fast enough that 5-min cache is wrong more often than right). In-memory only — never persisted across restarts. Two unit tests (`test_rejection_cooldown_skips_re_check`, `test_rejection_cooldown_excludes_kill_switch_and_liquidity`).

**Risk-substrate observation**: per the local rule `.claude/rules/risk.md`, the 6-layer hierarchy still runs in order via `check_signal`. The cooldown is a **pre-layer-1 short-circuit**, not a new layer — it preserves the "never bypass risk checks" invariant by only skipping re-checks of already-rejected signals within a cooldown window. The hierarchy itself is unchanged.

---

## 9. Hidden hazards

1. **Partial implementation, PR #78**: the `AuditTrail` wiring relies on the timer being enabled on gmk. If the operator misses `systemctl --user enable --now sibyl-audit-rotate.timer` after deploy, JSONL growth (~3 MB/day) will go unbounded. The deploy-conf SOT (`scripts/check-deploy-extras.sh`) does NOT enforce timer-enabled state. → P2 follow-up: add a one-time bootstrap step or operator-checklist item.
2. **PR #71 trip-row contains positional fields `positions_open` and `orders_open` that default to 0** (`pg_event_bus.py:172-173`). The `KillSwitchEvent` dataclass has these — verify on gmk that they aren't always reported 0 because the kill switch fires before the trader's position tracker updates. Doesn't break wiring but may make event payloads less informative than intended.
3. **PR #73 `domain` attribution assumes 1-to-1 paper trader → domain**. If `domain_names[0]` is used for a multi-domain trader (e.g. a hypothetical aggregator), trips will be misattributed. Today's paper traders are 1-to-1 so this is fine, but flag for future refactors. Unit test pins kwarg threading but doesn't catch multi-domain mis-attribution.
4. **PR #80 false-green window**: when AAPL is stale but ZTS refreshed, the panel now shows green. This is the intended trade-off but creates a new failure-mode for "one specific ticker is mid-pipeline corrupted". The audit's own R-LIVE-2 (per W2's halt-panel split-brain) is structurally the same shape: panel claims health using a proxy signal. The mitigation is PR #82's `.last_check` sidecar (post-anchor), which gives a true "ingest invocation succeeded" signal independent of the data dir state.
5. **PR #81 cooldown cache is per-process, in-memory**. Restart loses cooldown state — first cycle of a fresh trader will surface the rejection (and write the audit row + trades.jsonl row that the cooldown was added to suppress). After a systemd restart cycle, expect ~1 noisy cycle per domain before cooldown re-warms. Acceptable but worth noting.
6. **Excluded layer `liquidity` from cooldown** assumes the order book moves fast. For ForecastEx and other low-volume venues, this assumption may not hold and the original noise pattern returns. Not regressing but worth measuring.
7. **PR #71 banner removal happened in PR #75 the same day, while the audit was anchored on the postmortem**. The 2026-05-14 live-anchor evidence ("4 halts stuck with `reason=auto_halt`, `halted_at=null`") is still observable on gmk — the wiring lands writes, but the `/api/portal/halts/active` handler doesn't yet *read* the joined `sibyl_events.trip` row. PR #71+#73+#75 close the *write* gap; the *read* gap remains the W2 fix proposal. The banner removal was therefore arguably premature relative to the user-facing surface; left in this PR sweep as a flag for W8 prioritization.
8. **OpenAPI drift is pre-existing baseline** (8 routes). Not introduced by these 12 PRs but unchanged-by them either — the doc-drift PR (#76) only touched CLAUDE.md and monitoring/README.md, not `portal_openapi.yaml`. Flag for W8 as a separate P2 item.
9. **PR #72 fix to `asyncio.run` per asset**: noted that the 1d ohlcv path had the same latent bug — "Probably worked by luck when run sparingly, but the cleanup race was waiting to bite." Fix was bundled into the same PR, so historical 1d ingests may have silently lost the 2nd-4th asset under certain timing. Verify gmk parquet sizes for crypto 1d ohlcv look symmetric across BTC/ETH/SOL/AVAX.
10. **PR #79 `tests/unit/monitoring/conftest.py` autouse teardown** clears `_key_table` after every monitoring test. This is the right fix for the flake but creates a sharp implicit dependency: any new monitoring unit test that *expects* a pre-populated key table (e.g. testing live auth) must explicitly opt in via re-`reload_keys()`. Worth a comment in `conftest.py` (currently present per the PR's stated edits, but worth verifying in a follow-up).

---

## Verification

- `git log 376f3ce5..HEAD --oneline` → 14 commits (12 in scope, 2 post-anchor).
- `git diff 376f3ce5..HEAD -- docs/api/portal_openapi.yaml` → empty.
- `git log 376f3ce5..HEAD -- src/sibyl/monitoring/portal_routes.py` → empty (zero new/modified routes).
- `git log 376f3ce5..HEAD -- src/sibyl/monitoring/ops_dashboard.py` → one commit (#80, freshness-canary).
- `scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard --factory _bg_app_factory` → 8 drifted routes, all pre-existing.
- `grep -n KILL_SWITCH\|SIGNAL\|RISK_CHECK\|ORDER_SENT\|ORDER_FILL\|ORDER_REJECTED\|SETTLEMENT\|OPERATOR_OVERRIDE\|MARKET_SNAPSHOT src/sibyl/monitoring/audit_trail.py` → 9 distinct event types confirmed.
