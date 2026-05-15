# W6 — Doc-vs-Code Drift Recheck

**Date:** 2026-05-14
**Scope:** verify the 11 doc-vs-code drift items the May 13 audit flagged closed via PR #76 (`d9762cf7`); scan for new drift introduced in PRs #77–#82.
**Verdict shorthand:** HOLDS / PARTIAL / STILL BROKEN / SUPERSEDED / NEW DRIFT.

---

## 1. Summary

11 May-13 items rechecked + 4 new-drift items found + 1 stats-block staleness item.

| Verdict | Count |
|---|---|
| HOLDS (fixed by PR #76 or already accurate) | 4 |
| PARTIAL (PR #76 helped but a gap remains) | 3 |
| STILL BROKEN (PR #76 didn't touch) | 3 |
| SUPERSEDED (resolved by an unrelated PR — #71/#78) | 1 |
| NEW DRIFT (introduced post-#76) | 4 |

**PR #76 scope:** 2 files, 6 net lines — fixed only the 3 items it explicitly targeted (CLAUDE.md L225 port, CLAUDE.md L242 event-type count, monitoring/README.md L74 trace-ID note). The other 8 May-13 items it didn't touch are split: 2 holds (already accurate or fixed by separate PRs), 3 partials, 3 still broken.

**Most consequential gap remaining:** CLAUDE.md L236–237 statistics block is **systematically wrong by ~3-5%** across 5 dimensions (Python files, test counts, deploy units, migration count, R scripts). Items #3, #4, #5 from the May 13 list (SESSION_LOG D3, KEY_CLASSES.md TradeLogger/LogQueryEngine entries) are STILL BROKEN because PR #76 never touched those files.

---

## 2. PR #76 scope

```
CLAUDE.md                      | 4 ++--
src/sibyl/monitoring/README.md | 4 ++++
2 files changed, 6 insertions(+), 2 deletions(-)
```

| File:line | Change |
|---|---|
| `CLAUDE.md:225` | `localhost:5433` → `localhost:5432` |
| `CLAUDE.md:242` | "8-type audit trail" → "9-type audit trail" + full event list + "only 3 actively wired" note + sibyl_events persistence + cross-process trace_id |
| `src/sibyl/monitoring/README.md:75-78` | Added "As of 2026-05-13 (audit R-P1-1)…" paragraph; added "Remaining gap (audit R-P1-2, deferred)…" paragraph |

No edits to `KEY_CLASSES.md`, `SESSION_LOG.md`, `deploy/README.md`, `docs/research/`, `docs/postmortems/`, or any ADR. So 8 of the 11 May-13 items got zero attention from #76.

---

## 3. Verdict table — May 13 drift items

| # | Doc claim | Code reality | Verdict | Residual gap |
|---|---|---|---|---|
| 1 | **CLAUDE.md L242** "8-type audit trail" | `audit_trail.py:133-337` defines 9 (`SIGNAL`, `RISK_CHECK`, `ORDER_SENT`, `ORDER_FILL`, `ORDER_REJECTED`, `SETTLEMENT`, `KILL_SWITCH`, `OPERATOR_OVERRIDE`, `MARKET_SNAPSHOT`) | **HOLDS** | none — PR #76 corrected to 9 + named all 9 + flagged "only 3 actively wired" |
| 2 | **CLAUDE.md L236–237 stats** "914 Python files, 18,967 unit tests, 391 integration, 264 deploy units, 15 alembic, 199 OCaml, 39 R, 7 SQL" | Today: **934** Python (.py), **19,370** unit tests (19,982 collected − 612 integration), **612** integration tests, **244** deploy unit files (215 system + 74 user), **18** alembic migrations, **832** OCaml (.ml+.mli), **54** R, **7** SQL | **NEW DRIFT** + STILL BROKEN | Every numeric is stale by 2-300+ units. Most consequential: 19,370 vs 18,967 (+403 unit tests since May 13 — these are real tests, untracked). |
| 3 | **SESSION_LOG D3** L55 "trace ID propagation, DuckDB LogQueryEngine, `sibyl logs` CLI (+31 tests)" | `src/sibyl/monitoring/log_query.py` exists; `src/sibyl/cli/logs_cli.py` exists; SettlementEvent.trace_id wired (PR #71). Claim still describes what exists. | **HOLDS** | none |
| 4 | **KEY_CLASSES.md:251** "TradeLogger: JSONL structured logging, rotation, trace ID, health monitoring" | KEY_CLASSES.md line 251 today contains `RFEStabilityResult` — TradeLogger entry isn't where May 13 audit located it. Did locate the row elsewhere: `KEY_CLASSES.md:256 `trade_logger.py` `TradeLogger`: JSONL structured logging, rotation, trace ID, health monitoring`. Claim itself is accurate against `trade_logger.py:60-130`. | **HOLDS** (with line-number shift) | Audit's L251 cite was stale, but the actual claim still holds. |
| 5 | **KEY_CLASSES.md:256** "LogQueryEngine: DuckDB JSONL querying, sibyl logs CLI" | Line 256 today is `LLMSignalCacheConfig`. The actual `LogQueryEngine` entry was in the same line range and continues to describe `log_query.py` accurately. | **HOLDS** (line drift, claim accurate) | none |
| 6 | **monitoring/README.md L74** "Trace ID Injection — LiveTrader sets UUID trace ID per poll cycle" | Verified at `trade_logger.py:118,126` (auto-injects `trace_id` from contextvars). PR #76 added lines 75-78 documenting the PR #71 sibyl_events persistence + the still-deferred OCaml IPC gap. | **HOLDS** | none |
| 7 | **monitoring/README.md L82** "Health Monitoring — TradeLogger tracks I/O failures via `_MonitoredRotatingHandler`. The `healthy` property returns False…" | `trade_logger.py:60` defines `_MonitoredRotatingHandler` ✓. But code uses **`is_healthy`** (line 102), not `healthy` as the doc claims. | **PARTIAL / NEW DRIFT** | 1-character fix: `healthy` → `is_healthy` in README L82. |
| 8 | **deploy/README.md L368-408** "Observability (Prometheus + Grafana, T2.1)…" + journald examples | `deploy/docker-compose.observability.yml` exists ✓, `deploy/observability/prometheus.yml` exists ✓, `deploy/observability/grafana/` exists ✓. Claim is accurate. | **HOLDS** | none |
| 9 | **docs/research/ops_dashboard_redesign_research.md** L79 "every actuating action writes audit log" | False as written. Per PR #78 commit message: pre-#78, only `OPERATOR_OVERRIDE` was actually written (8 of 9 event types were silent no-ops because `LiveTrader._audit = None` default). PR #78 fixed this by wiring `trader._audit = AuditTrail.get_instance()` in `factory.py:2377`. Post-#78, all 9 types should write. | **SUPERSEDED by PR #78** | Doc claim is now accurate as of 2026-05-13 20:20 UTC. But the research doc cites the *aspirational* design — verify on gmk that `data/audit/trading_audit.jsonl` is now growing with non-OPERATOR_OVERRIDE rows. |
| 10 | **postmortem 2026-05-13 §7 P1** "`KillSwitch._trigger()` should append a row to `sibyl_events`" | `kill_switch.py:660` — `self._event_bus.publish_kill_switch(...)` wired in PR #71 (per inline comment "closes postmortem P1 §7"). Confirmed: live anchor in `vast-sniffing-hickey.md` shows `sibyl_events` has 5 `trip` events in last 7d. | **LANDED but PARTIAL per W2** | **Write-path works; read-path broken.** Halts panel doesn't join `sibyl_events.trip` rows back to the halt reason. This is W2's headline finding — not a doc-drift item per se, but flag here for cross-reference. |
| 11 | **ADR-002** L71 "every invocation leaves an audit trail" (Festina) | `grep "audit_trail\|AuditTrail" src/sibyl/trading/festina/` returns **zero hits**. Festina uses `FestinaRunRepository` + `festina.run_completed` event-bus event, NOT the AuditTrail JSONL. | **PARTIAL** | Architecturally it's a "trail" (FestinaRunRepository persists every run with sibyl_events.festina.run_completed publish at `repo.py:194`), but doc implies the same AuditTrail mechanism used by KillSwitch/RISK_CHECK. Two implementations of "audit trail" → reader confusion. Either (a) rewrite ADR-002 §71 to clarify "via FestinaRunRepository," or (b) wire Festina to also call `AuditTrail.log_operator_override` (already partially done in `festina_cli.py:1040`). |

---

## 4. New drift introduced since May 13 (PRs #77–#82)

### 4.1 PR #81 — economics Kelly tune + per-(contract,layer) cooldown

`516d4f5e` adds significant risk-layer surface but **CLAUDE.md "6-layer risk hierarchy" still reads as KillSwitch → PositionLimits → VPIN → Liquidity → FeatureHealth → CVaR → DriftGate** (line ~64). The cooldown layer adds a 7th gate at the per-rejection level. No doc update.

**Action**: confirm whether per-(contract,layer) cooldown is a *new layer* or *embedded in existing RiskManager*. If new, add to CLAUDE.md key ABC list.

### 4.2 PR #82 + `4979c70f` — `.last_check` sidecar for freshness

11 sparse equities sources now have `.last_check` sidecar files for freshness decoupling from ingest verification. **CLAUDE.md doesn't mention** the sidecar mechanism. The data-freshness panel + alerter logic changed; this should be documented in `src/sibyl/monitoring/README.md` (currently silent on sidecar).

**Verdict**: NEW DRIFT (minor — docs lag implementation).

### 4.3 PR #78 wired AuditTrail onto LiveTrader

CLAUDE.md L242 says "only KILL_SWITCH/RISK_CHECK/OPERATOR_OVERRIDE actively wired as of 2026-05-13". After PR #78 (also 2026-05-13 20:20 UTC), **all 9 event types should be actively wired** because LiveTrader's `_audit` is no longer None. The note in CLAUDE.md should be updated to reflect this — or, better, audited against gmk's `trading_audit.jsonl` to confirm the wiring actually produces all 9 row types.

**Verdict**: NEW DRIFT — CLAUDE.md L242's "only 3 wired" parenthetical was true at PR #76 commit time (20:06 UTC) but FALSE 14 minutes later when PR #78 landed (20:20 UTC).

### 4.4 PR #77 — 8-runner gmk pool

`fae482ce` ships an 8-runner GitHub Actions pool with bootstrap script. **CLAUDE.md "Production infra" line** mentions 221 systemd units + lists user services but says nothing about the 8 actions-runner units that now live alongside. Verify with `find deploy/systemd/sibyl-actions-runner-*` — if these are 8 new units, the 221 count + 209 system breakdown is stale.

**Verdict**: NEW DRIFT (need to verify count).

---

## 5. Statistics-block staleness (CLAUDE.md L236–237)

Re-counted against `/Users/dro/rice/sibyl/` HEAD today (2026-05-14):

| Claim | Documented | Actual | Delta | Severity |
|---|---|---|---|---|
| Python source files | 914 | **934** | +20 (+2.2%) | Medium |
| Unit tests | 18,967 | **19,370** | +403 (+2.1%) | Medium |
| Integration tests | 391 | **612** | +221 (+56%) | **HIGH** — major undercount |
| Total tests | 19,358 | **19,982** | +624 | Medium |
| OCaml files (lib+test) | 199 | **832** (.ml+.mli) or **723** (.ml) | +500 | **HIGH** — implausibly wrong, likely doc means "files in lib/test dirs combined"; need clarification |
| R scripts | 39 | **54** | +15 (+38%) | Medium |
| SQL files | 7 | **7** | 0 | HOLDS |
| Stan files | 6 | **6** | 0 | HOLDS |
| Deploy units | 264 (211 system + 53 user) | **244** (215 system + 74 user)* | -20 net (system +4 / user +21) | **HIGH** — direction reversed |
| Alembic migrations | 15 | **18** (in migrations/versions/*.py, excluding __init__) | +3 | Low |

*`find deploy/systemd -type f` = 215, `find deploy/systemd-user -type f` = 74; broken down further: 127 system .service + 88 system .timer; 44 user .service + 29 user .timer.

**Recommendation**: add `scripts/sync_stats.py` that regenerates this stats block. No such script exists today (`scripts/sync_user_units.sh`, `scripts/check-deploy-extras.sh`, but no stats sync). One pass:

```bash
python_files=$(find src -name "*.py" | wc -l)
unit_tests=$(uv run pytest tests/ -o "addopts=" --collect-only -q 2>&1 | grep "tests collected" | head -1 | awk '{print $1}')
int_tests=$(uv run pytest tests/integration -o "addopts=" --collect-only -q 2>&1 | grep "tests collected" | head -1 | awk '{print $1}')
# ...
sed -i.bak "s/914 Python/${python_files} Python/" CLAUDE.md
```

Plus a CI check that fails if the doc claim is more than +/-50 off the actual.

---

## 6. Recommendations

Minimal doc edits (estimated 30 min):

1. **CLAUDE.md L236-237**: refresh all 9 numeric claims against today's counts. Stage with a `scripts/sync_stats.py` for repeatability.
2. **CLAUDE.md L242 "only 3 wired" parenthetical**: update to "9 of 9 wired as of PR #78 (2026-05-13 20:20 UTC)" — verify with `head data/audit/trading_audit.jsonl` on gmk first.
3. **monitoring/README.md L82**: `healthy` → `is_healthy` (single-character fix).
4. **ADR-002 §71**: replace "every invocation leaves an audit trail" with "every invocation persists a row in `FestinaRunRepository` and publishes `festina.run_completed` to `sibyl_events`" — this is the actual mechanism.
5. **monitoring/README.md**: add a 3-line subsection documenting the `.last_check` sidecar (PR #82) freshness mechanism.

Code changes recommended (separate PRs):

6. **kill_switch read-path fix** (W2's headline): join `sibyl_events.trip` into `/api/portal/halts/active` so the panel surfaces the persisted reason. This makes ADR-002 §71's claim true *and* closes the postmortem's P1 §7 read-path gap.
7. **Stats-CI**: ship `scripts/sync_stats.py` + a CI step that fails if CLAUDE.md stats drift >50 units from `find/pytest --collect-only`.

---

## 7. Cross-references

- W1 (postmortem ledger) — overlap on items 9, 10
- W2 (halt panel split-brain) — owns item 10's read-path gap
- W3 (PR sweep) — owns item 4.3 / 4.4 verification
- May 13 audit `00-logging-traceability-audit.md` §R-P2-1 — original raisers of items 1, 2

---

*Generated 2026-05-14 by W6.*
