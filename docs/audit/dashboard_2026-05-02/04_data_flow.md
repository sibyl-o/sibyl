# W4: Dashboard Data Flow Audit

**Date:** 2026-05-02
**Scope:** Every HTTP route + the `/ws/live` WebSocket exposed by `sibyl.monitoring.ops_dashboard:create_app` and the router built by `sibyl.monitoring.portal_routes.build_router`.
**Method:** static read of `src/sibyl/monitoring/ops_dashboard.py` (2,551 lines), `src/sibyl/monitoring/portal_routes.py` (2,758 lines), `src/sibyl/monitoring/decision_support.py`, `src/sibyl/monitoring/audit_trail.py`, `src/sibyl/monitoring/strategy_kill_switch.py`, `src/sibyl/learning/{settlement_bus,pg_event_bus,anomaly_to_ticket}.py`, `src/sibyl/chat_ops/notify_listener.py`, and migration `migrations/versions/010_chat_actions_notify.py`.

The dashboard is built as a single FastAPI app: the legacy `/api/*` reader endpoints live in `ops_dashboard.create_app()` (routes inlined on `app`), while `build_router()` mounts the portal `/api/portal/*` and `/pages/*` routes via `app.include_router`, and `register_ws_routes(app)` attaches `/ws/live` directly on the app (not the router — see comment at `portal_routes.py:2680`).

## Section 1 — Endpoint Inventory by Area

All readers funnel through one `DashboardDataReader` instance constructed in `create_app()` at `ops_dashboard.py:1493` with a 2.0-second TTL + mtime cache (`_cached_read` at `ops_dashboard.py:121`). A second `DashboardDataReader` is built inside `build_router()` at `portal_routes.py:743` for the portal-side endpoints — **two reader instances per process, two independent caches**, which means `/api/risk` and `/api/portal/halts/active` can briefly disagree. (Doc-vs-code drift; see Section 4.)

### 1.1 Trading state (paper books, strategies, trades, settlements)

| Endpoint | File / Path | Source | Caching | Consumer | Failure mode |
|---|---|---|---|---|---|
| `GET /api/trading` | `ops_dashboard.py:1884` | `data/paper_*_state.json` (9 files) + OCaml `ocaml/data/dx_edge_harvest_checkpoint.json`; cross-ref `models/registry.json` | mtime + 2s TTL per file (`_cached_read`) | Live, Strategies pages | Returns `[]` if `data/` missing; per-file errors silently skipped (`_parse_paper_state` returns None) |
| `GET /api/strategies` | `ops_dashboard.py:1699` | 4 sources merged: `compute_attribution()` (RecommendationQueue) + per-domain paper books + `read_festina()` + `data/halts/*.halt` files | None at endpoint (each sub-call does its own caching); 4 try/except islands so one source's failure leaves the others intact | Strategies, Live, Settings | Returns `{error, strategies: []}` on outer exception; each block silently skips on inner exception |
| `GET /api/trades` | `ops_dashboard.py:1916` | `logs/trading/trades.jsonl` + `logs/trading_v*/trades.jsonl` (versioned dirs) | mtime + 2s TTL; oversamples 5x for snapshot-filtering | Live page (recent trades pane) | Returns `[]` on read failure; partially-parsed lines silently skipped (`_tail_jsonl` at `ops_dashboard.py:426`) |
| `GET /api/experiments` | `ops_dashboard.py:1924` | `logs/trading/experiments.jsonl` | mtime + 2s TTL | Audit page | `[]` if file missing |
| `GET /api/settlements` | `ops_dashboard.py:1987` | Derived from paper states (positions w/ settlement_date / expiry / expires_at / expiration) | Inherits paper-state cache | Live page settlements pane | Empty list if no positions; bad date strings silently skipped |
| `GET /api/execution-quality` | `ops_dashboard.py:1947` | `read_trade_log(limit=500)` + `read_paper_states()` | Inherits sub-call caches | Strategies page | Falls back to paper-state totals when trade log sparse; never raises |
| `GET /api/processes` | `ops_dashboard.py:1953` | `data/paper_{domain}_pid` PID files + `/proc/{pid}` liveness check + state-mtime fallback (<120s = alive) | Inherits paper-state cache | Live, Markets pages | `alive=False` when both PID file and mtime fall through; never raises |
| `GET /api/portfolio-greeks` | `ops_dashboard.py:2239` | `/tmp/sibyl-dx/portfolio_greeks.json` | mtime check on every call (no TTL — `time.time() - stat.st_mtime`) | Live page Greeks card | Returns `{status: missing/stale/corrupt, ..., n_options_positions: 0, ...}` — explicit status field. **No zero-fill ambiguity** (audit fix). |

### 1.2 Models / autopilot

| Endpoint | Source | Caching | Consumer | Failure mode |
|---|---|---|---|---|
| `GET /api/models` (`ops_dashboard.py:1908`) | `models/registry.json` parsed by `_parse_model_registry` (`ops_dashboard.py:469`) | mtime + 2s TTL | Models page | Returns `[]` on JSONDecodeError or missing file |
| `GET /api/autopilot` (`ops_dashboard.py:1972`) | `ModelRegistry().get_production(d)` + `get_shadow_production(d)` per domain + tail of `data/audit_trail.jsonl` (last 10k lines) for `autopilot_retrain` / `autopilot_canary` events | None at endpoint (`ModelRegistry` itself reads JSON or PG depending on `SIBYL_REGISTRY_BACKEND`) | Models page autopilot strip | Returns `{error, domains: {}, decisions: []}` on outer exception |
| `GET /api/equities/performance` (`ops_dashboard.py:2158`) | `models/<production-equities-model>/metadata.json` + equities paper state | per-call file read (no caching of metadata) | Models page, Festina page | Logs+continues on metadata read failure; equity_curve omitted if pnl_history empty |
| `GET /api/crypto/performance` (`ops_dashboard.py:2207`) | `models/<production-crypto-model>/metrics.json` + crypto paper state | per-call file read | Models page | Logs+continues on read failure |
| `GET /api/tournament` (`ops_dashboard.py:2384`) | `data/tournament/leaderboard_latest.json` | per-call read | Models page tournament strip | Returns `{stale_seconds: -1}` if file missing; preserves stale data otherwise |

### 1.3 Risk / halts / data freshness

| Endpoint | Source | Caching | Consumer | Failure mode |
|---|---|---|---|---|
| `GET /api/status` (`ops_dashboard.py:1695`) | Aggregates `read_paper_states()` + `read_ipc_status()` + `read_model_registry()` + `read_risk_state()` | All sub-readers cached; this endpoint is essentially free after warm-up | Live page topbar | Inherits sub-reader failure modes; halts count derives from `risk_state.kill_switches` |
| `GET /api/risk` (`ops_dashboard.py:1931`) | Delegates to `decision_support.list_active_halts(paper_states=...)` (`ops_dashboard.py:728`) | Reuses paper-state cache | Live, Strategies pages | `kill_switches` may be empty; never raises |
| `GET /api/portal/halts/active` (`portal_routes.py:1421`) | `decision_support.list_active_halts(paper_states=reader.read_paper_states())` — **same source as `/api/risk`** but mounted on the portal-side reader | portal-reader mtime + 2s TTL (independent from `/api/risk`) | Live page Active-halts widget, Strategies page HaltCard | Returns `{halts: [], count: 0}` on exception |
| `GET /api/portal/risk-gates` (`portal_routes.py:1347`) | Tail of `data/audit/trading_audit.jsonl` filtered to `event_type=RISK_CHECK`, last 2000 lines, walked newest-first | Per-call file read (no TTL) | Live page risk-strip | Returns 6 layers all `currently_tripped=False, last_trip_ts=None` if audit unreadable |
| `GET /api/data-freshness` (`ops_dashboard.py:1961`) | `_DATA_SOURCES` table: 30 mtime probes against `data/crypto/*.parquet`, `data/equities/<ticker>/*.parquet`, `models/registry.json`, `data/supervisor_state.json`, `data/allocation.json` | Per-call `os.stat` (no caching) | Live page data-freshness strip | Each source independently fails-soft to `exists=False, age_s=None, stale=True` |
| `GET /api/risk-report` (`ops_dashboard.py:1993`) | `read_paper_states()` + `read_model_registry()` → positions + equity series → `PortfolioRiskAnalyzer.daily_report()` | Inherits sub-reader caches | Risk page | Inherits failures from sub-readers |
| `GET /api/db-health` (`ops_dashboard.py:2046`) | `SibylDatabase.pool_stats()` + per-domain DB pool stats (NFL/MLB/NHL) | 30s TTL stored in closure (`_db_health_cache`, `_db_health_ts`) | Settings page DB health card | Returns per-pool `{error: ...}` on failure; aggregate `_total` continues |
| `GET /api/allocation` (`ops_dashboard.py:1943`) | `data/allocation.json` | mtime + 2s TTL | Live page allocation card | `{configured: false}` if file missing or unparseable |
| `GET /api/festina` (`ops_dashboard.py:1967`) | `FestinaRunRepository.get_latest()` (PG `festina_runs`) + `FestinaStalenessCheck()` probe + 30-row tail of `festina_runs` for override-rate | None | Festina page summary | `{enabled: false, message}` on import or PG failure; `staleness.probe_error=True` rendered distinctly from "fresh" |
| `GET /api/portal/festina/details` (`portal_routes.py:1914`) | `read_festina()` + 5 direct PG queries against `festina_shadow_positions` / `festina_runs` / `festina_source_stats` / `festina_composite_stats` + `subprocess.check_output(['sibyl', 'festina', 'weights'])` | None | Festina page main panes | Each sub-query independently best-effort; subprocess timeout 5s; weights fall back to empty list |
| `GET /api/supervisor` (`ops_dashboard.py:1957`) | `data/supervisor_state.json` | mtime + 2s TTL | Settings page supervisor card | `{available: false}` if missing |
| `GET /api/ipc` (`ops_dashboard.py:1912`) | All known files in `/tmp/sibyl-dx/` (10 file taxonomy at `ops_dashboard.py:544`) | Per-call `os.stat`+read (no TTL) | Live page IPC strip | Per-file independent: `exists=False` on missing; classifies `required` vs `conditional` so missing-conditional isn't red |
| `GET /api/options/status` (`ops_dashboard.py:2281`) | Async `systemctl --user show ExecStart sibyl-options-proxy` + `is-active` + `data/options_order_ledger.json` line-count + `/tmp/sibyl-dx/options_market_data.json` mtime | Per-call subprocess + file read | Markets page | `proxy_mode=unknown` on subprocess failure; ledger counts default to 0 |
| `GET /api/ingestion/status` (`ops_dashboard.py:2357`) | Async `systemctl --user status sibyl-ingest-equities.timer` parsed for `Active:` / `Trigger:` lines | Per-call subprocess (5s timeout) | Settings page ingestion card | `timer_active=None` on failure |

### 1.4 Festina (production strategy)

| Endpoint | Source | Caching | Consumer | Failure mode |
|---|---|---|---|---|
| `GET /api/festina` | See above | None | Festina summary card | `{enabled: false}` |
| `GET /api/portal/festina/details` | See above | None | Festina full page | Per-sub-section degradation |

### 1.5 ChatOps (chat_actions, intake, scrapers, digests, lessons)

| Endpoint | Source | Caching | Consumer | Failure mode |
|---|---|---|---|---|
| `GET /api/portal/chatops/actions` (`portal_routes.py:1533`) | PG `chat_actions` via `ChatActions.{pending, consumable, list_recent}()` | None (PG query each call) | ChatOps page | `{actions: [], count: 0, error}` on exception |
| `POST /api/portal/chatops/actions/{id}/resolve` (`portal_routes.py:1576`) | PG UPDATE on `chat_actions` via `ChatActions.{confirm, deny}()` + emits `chat_action_state_change` to `LiveEventBus` | n/a | ChatOps approve/deny buttons | 404 on missing; 409 on already-resolved (raced Telegram) |
| `GET /api/portal/chatops/intake/voice` (`portal_routes.py:1631`) | `data/research/voice_notes/*.json` glob, mtime-sorted | Per-call directory walk (no TTL) | ChatOps voice pane | `{items: [], count: 0}` if dir missing or readdir fails |
| `GET /api/portal/chatops/intake/photo` (`portal_routes.py:1644`) | `data/research/photo_notes/*.json` | Per-call walk | ChatOps photo pane | Same as voice |
| `GET /api/portal/chatops/scrapers` (`portal_routes.py:1657`) | `sibyl.research.browser_scrapers.REGISTRY` + `data/research/scrape/<source>/*.md` glob | Per-call | ChatOps scrapers list | `[]` on registry import failure |
| `GET /api/portal/chatops/scrapes/{source}` (`portal_routes.py:1702`) | Newest `*.md` under `data/research/scrape/<source>/`; capped 50KB | Per-call | ChatOps source detail | 404 on missing source / no files; **path-traversal-guarded** by `_safe_source_name` (alphanumeric + `_-`, len ≤ 64) |
| `POST /api/portal/chatops/scrapers/{source}/run` (`portal_routes.py:1726`) | `scrape_source(source)` (subprocess) + emits `scrape_completed` event | 5-min per-source rate limit (`_LAST_SCRAPER_RUN` module-level dict) | ChatOps Run-Now button | 429 if rate-limited; 404 if unknown source |
| `GET /api/portal/chatops/routine-log` (`portal_routes.py:1769`) | `$CLAUDE_ROUTINES_LOG_DIR/*.log` (default `/home/sibyl/claude-routines/logs`); 50k-line tail per file | Per-call | ChatOps routines pane | `{logs: [], count: 0}` if dir missing |
| `GET /api/portal/chatops/digests` (`portal_routes.py:1873`) | `data/llm_reports/operator_brief_*.md` mtime-sorted, 50KB-capped per file | Per-call | ChatOps digests pane | `{digests: []}` on dir missing |
| `GET /api/portal/lessons` (`portal_routes.py:2355`) | PG `lessons` table via `LessonsStore.list_recent()` | None | ChatOps + Architect lessons widgets | `{lessons: [], count: 0, error}` on exception |
| `POST /api/portal/lessons` (`portal_routes.py:2415`) | `LessonsStore.write()` PG INSERT | n/a | Mac session-debrief hook | 400 on validation; `{ok: false, error}` on PG failure |

### 1.6 Audit + LLM

| Endpoint | Source | Caching | Consumer | Failure mode |
|---|---|---|---|---|
| `GET /api/audit-trail` (`portal_routes.py:764`) | `data/audit/trading_audit.jsonl`, last 50k lines, in-memory filter | Per-call full tail read (50k lines) | Audit page | `[]` on read failure |
| `POST /api/llm/ask` (`portal_routes.py:789`) | `llm_nlq.answer()` → local Ollama tool-call loop | Server-side cap of 5 tool-calls (default 3) | ChatOps LLM pane | Returns `{text: "backend error: ...", error: ...}` rather than 500 |

### 1.7 Architect (DuckDB knowledge graph)

| Endpoint | Source | Caching | Consumer | Failure mode |
|---|---|---|---|---|
| `GET /api/architect/state` (`ops_dashboard.py:2098`) | `KnowledgeGraph(db_path=data/architect.duckdb)` snapshots/decisions/track-record | Per-call (DuckDB connection opened+closed) | Architect page | `{error: "architect not available"}` |
| `GET /api/architect/decisions` (`ops_dashboard.py:2119`) | `KnowledgeGraph.recent_decisions(limit)` | Per-call | Architect decisions table | `[]` on failure |
| `GET /api/architect/graph` (`ops_dashboard.py:2137`) | `KnowledgeGraph.cross_correlations()` | Per-call | Architect graph view | `{correlations: []}` |

### 1.8 Misc / portal infrastructure

| Endpoint | Source | Caching | Consumer | Failure mode |
|---|---|---|---|---|
| `GET /pages/{name}` (`portal_routes.py:747`) | `static/portal/pages/<name>.html` from disk | None — disk read per call | Portal SPA shell | Returns `<div class='page-error'>...</div>` HTML on missing or unreadable file (never 500) |
| `GET /` (`ops_dashboard.py:1664`) | `static/portal/index.html` | None | Browser entry | Falls back to embedded scaffold HTML if file missing |
| `GET /portal/widget/{widget_id}` (`portal_routes.py:1274`) | Generated HTML shell (no disk read) | n/a | Pop-out widget windows | `widget_id` is sanitized to alnum+`-_.` and capped at 64 chars |
| `GET /api/portal/grafana-embeds` (`portal_routes.py:1095`) | `SIBYL_GRAFANA_PUBLIC_URL` env + hardcoded panel-ID taxonomy | None | Live, Risk, Markets pages (Grafana iframes) | Returns `{base_url_set: false, panels: {...}}` with empty URLs if env unset |
| `GET /api/portal/recommendations` (`portal_routes.py:1168`) | `RecommendationQueue.current_state()` (in-memory + JSONL backing on disk) | None | Live page rec table | `{count: 0, error}` |
| `GET /api/portal/workspaces` (`portal_routes.py:1209`) | PG `portal_workspaces` table; falls back to `data/portal/workspaces.json` | None — `_try_pg()` probes `SELECT 1` per call | Settings page | Empty list on both PG + file failure |
| `GET/PUT/DELETE /api/portal/workspaces/{name}` | Same | None | Workspace save/load | 400 on bad name (`/` `\` newline); 404 on missing |
| `POST /api/portal/latency-stats` (`portal_routes.py:1291`) | Writes `data/llm_reports/latency_<date>.jsonl` + observes `sibyl_widget_render_seconds` Prometheus histogram | n/a | Portal JS perf reporter | Silently swallows file IO errors; 400 if no observations |
| `GET /api/portal/domain-health` (`portal_routes.py:1453`) | `StagnationScorecard().score_all()` | None | Alpha-health page | `{domains: [], error}` |
| `GET /api/portal/alpha-funnel` (`portal_routes.py:1478`) | `AlphaFunnel().report()` | None | Alpha-health page | `{stages: [], error}` |
| `GET /api/portal/hover-card?type=&id=` (`portal_routes.py:1511`) | strategy → `compute_attribution`; model → `models/registry.json` direct read; ticker → `data/equities/ticker_snapshots.json` + audit-trail tail filtered for `sec_alert` | None | Portal hover popovers | 404 when entity unknown; 400 for invalid type |
| `GET /api/portal/worklist` (`portal_routes.py:2150`) | 5 sources merged: `read_risk_state` + `RecommendationQueue.pending` + `LessonsStore.list_recent(kinds=['anomaly'], days=1)` + `festina_runs` cohort scan + `read_process_health` failed services | None at endpoint; sub-readers cached | Live page worklist | Each block in independent try/except — partial degradation only |
| `GET /api/portal/research` *(not present — see drift §4)* | n/a | n/a | n/a | n/a |
| `GET /api/research` (`ops_dashboard.py:1935`) | `research/categories/*.json` files | mtime + 2s TTL on the **directory** | Research page | `{total: 0, ...}` if dir missing |
| `GET /api/equities` (`ops_dashboard.py:1939`) | `data/equities/paper/state.json` | mtime + 2s TTL | Equities page | `{holdings: [], total_value_cents: 0, pnl_cents: 0}` |

### 1.9 ADMIN mutations

All check `Role.ADMIN`. All audit via `AuditTrail.get_instance().log_operator_override(...)` in best-effort try/except.

| Endpoint | Source-of-truth update sequence | Failure semantics |
|---|---|---|
| `POST /api/portal/halt-strategy` (`portal_routes.py:840`) | (1) `halt_file(strategy, reason)` writes `data/kill_switches/<strategy>.halted` (`strategy_kill_switch.py:137`); (2) `AuditTrail.log_operator_override(...)`; (3) `LiveEventBus.publish(kill_switch_change)` | Step 1 raises → endpoint returns `{ok: false, error}`. Steps 2 + 3 in nested try/except — failure logged but does not undo halt. **Halt file write is NOT atomic** (`Path.write_text` directly, no temp+rename — `strategy_kill_switch.py:144`). |
| `POST /api/portal/clear-killswitch` (`portal_routes.py:871`) | (1) `clear_halt(strategy, reason)` — archives halt file via `Path.rename` AND atomic-writes `paper_<domain>_state.json` with `kill_switch.triggered=False`; (2) audit; (3) WS broadcast | Halt-file rename is atomic; paper_state write IS atomic (temp+`.json.tmp`+`Path.replace`, see `strategy_kill_switch.py:191-193`). If halt-file rename succeeds but paper_state write fails, the in-memory KillSwitch on a running trader keeps tripping it back to halted. |
| `POST /api/portal/approve-rec` (`portal_routes.py:902`) | (1) `RecommendationQueue.mark(rid, status)` — JSONL append + in-memory state update; (2) audit; (3) WS broadcast `recommendation_decided` | Returns `{ok: false, error: rec not found}` if id unknown; queue write atomicity depends on `RecommendationQueue.mark` impl |
| `POST /api/portal/promote` (`portal_routes.py:958`) | **Does not mutate registry.** Enqueues `chat_actions` row of kind=PROMOTE; the chat-ops consumer applies the registry transition on Telegram-confirm | `ChatActions.request()` failure → `{ok: false, error}`; audit failure logged |
| `POST /api/portal/deprecate` (`portal_routes.py:1034`) | Same pattern as promote | Same |

The mutation pattern's main split-brain risk is `halt-strategy` itself (see §3 SPOFs).

## Section 2 — Live Event Pipeline End-to-End

### 2.1 The intended flow (per CLAUDE.md and `pg_event_bus` docstring)

1. `LiveTrader` settlement triggers `PgEventBus.publish(SettlementEvent)`.
2. `PgEventBus._persist_event` writes to PG `sibyl_events`.
3. PG `AFTER INSERT` trigger on `sibyl_events` calls `pg_notify('sibyl_settlement', ...)` (CLAUDE.md mentions this trigger; migration list shows 003 owns the table).
4. Other process's `_PgListener` (`pg_event_bus.py:402`) receives NOTIFY, calls `_on_notify`, fans out to local subscribers.
5. Dashboard's `LiveEventBus` subscribers fan out to `/ws/live` clients.

### 2.2 What the code actually does

| Link | File:line | Failure mode | Replay? |
|---|---|---|---|
| Settlement origin | `execution/live_trader.py:1511` calls `self._settlement_bus.publish(event)` | `LiveTrader.__init__` accepts `settlement_bus: SettlementBus | None` (`live_trader.py:152`). **No PgEventBus default.** If the orchestrator does not inject a `PgEventBus`, settlements are local-only. | `SettlementBus` has its own `_persistence_path` JSONL retry queue (`settlement_bus.py:62-64`) but that is per-process. |
| In-process delivery | `settlement_bus.py:71-108` `publish()` invokes each subscriber's `on_settlement` synchronously, captures exceptions per subscriber, retries on a deque, and persists the event JSONL. | Subscriber raises → captured into `_retry_queue` (size-bounded deque); if persistence_path unset, retry queue does not survive restart. | `replay_events()` at `settlement_bus.py:255` reloads the JSONL on restart but **the caller must call it** — there is no auto-replay. |
| PG persistence | `pg_event_bus.py:290` `_persist_event` does INSERT into `sibyl_events`. | On exception: `_pg_available=False`, schedules a 30s reconnect thread (`_schedule_reconnect`). **The event is NOT requeued** — local subscribers got it, but no PG row, no NOTIFY, no cross-process delivery. | None for the lost INSERT. |
| PG NOTIFY trigger | The trigger CLAUDE.md describes for `sibyl_events` is **not present in the migration list** — only `migrations/versions/010_chat_actions_notify.py` exists, which targets `chat_actions` and emits on channel `chat_actions_changed`. The `sibyl_events`-side trigger (channels `sibyl_settlement` / `sibyl_cross_domain`) referenced in `pg_event_bus.py:333` must be in `001_initial_schema.py` or `003_registries_and_state.py` — **not surfaced as a dedicated migration**. | If trigger absent, NO cross-process notifications. The listener loops forever waiting on `select`. | n/a |
| PG NOTIFY listener | `pg_event_bus.py:421` `_PgListener.run()` — daemon thread, dedicated reader connection, dispatches via `loop.call_soon_threadsafe(on_notify, channel, payload)` | Per-iteration try/except + `time.sleep(1)` on error. Dies silently if `_stop_event` is set (`stop()` called). **Connection drop mid-poll** → outer except logs and re-loops, but the dropped connection is not reopened (no reconnect logic inside `_PgListener` — only `PgEventBus._schedule_reconnect` for the publisher). | None for events fired during the connection-drop window. |
| Self-event filter | `pg_event_bus.py:367-369`: skip if `producer == self._producer_id`. | Ensures local subscribers don't get the event twice. | n/a |
| Local re-delivery | `pg_event_bus.py:373` `self._local_bus.publish(event)` re-runs subscribers in this process. | Same retry-queue semantics as origin process. | n/a |

### 2.3 LiveEventBus → /ws/live (the dashboard side)

| Link | File:line | Failure mode | Replay? |
|---|---|---|---|
| Bus singleton | `portal_routes.py:131` `LiveEventBus`; `get_event_bus()` at line 204 returns the per-process singleton. | Process-local only. **Each FastAPI worker / uvicorn process has its own bus.** Single-process default in `_bg_app_factory` (`ops_dashboard.py:2549`). Multi-worker deployment would split events across worker buses. | None. |
| Publish path 1 (HTTP mutations) | `halt-strategy`, `clear-killswitch`, `approve-rec`, `chatops/.../resolve`, `chatops/scrapers/.../run` all `await get_event_bus().publish({...})`. | Direct in-process — never crosses processes. | None. |
| Publish path 2 (cross-process chat_actions) | `migrations/versions/010_chat_actions_notify.py` trigger emits NOTIFY on `chat_actions_changed`; dashboard's `ChatActionsListener` (`chat_ops/notify_listener.py:45`) subscribes; on payload, it builds a `chat_action_state_change` event and calls `bus.publish_sync` (forwarded via `loop.call_soon_threadsafe`). | Listener thread dies → no log of death; `start()` returns False if PG unreachable; reconnect loop (1s → 30s exponential, `notify_listener.py:154-163`) handles drops. | None: NOTIFY payload is light (action_id, kind, status) — recipient must re-query PG to see the row. The listener does NOT replay missed NOTIFYs. |
| Publish path 3 (settlement → WS) | **Not wired.** `LiveTrader`'s `SettlementBus` does not publish into `LiveEventBus`. There is no subscriber on the dashboard's `PgEventBus` (the `AnomalyToTicketSubscriber` started at `ops_dashboard.py:2502` writes to `research_queue` PG table, not the WS bus). Settlement events therefore reach the dashboard ONLY through (a) the audit trail tail read by `/api/audit-trail`, and (b) the per-run paper-state mtime poll. | Operator does not see real-time settlement on `/ws/live`. | n/a |
| WS subscribe | `portal_routes.py:2699` `ws_live`: hand-checks `X-API-Key` (or `?api_key=` for browsers), refuses with code 4401 BEFORE accept, sends `hello` greeting, then loops `await sub.queue.get()`. | Per-subscriber queue is bounded at `QUEUE_MAX = 64` (`portal_routes.py:146`); on overflow `publish()` silently drops the event for that subscriber (`portal_routes.py:179`). **No high-water mark logged**, no metric incremented. | None — a slow consumer silently misses events. |
| Disconnect | `WebSocketDisconnect` in the `try`; finally calls `bus.unsubscribe(sub)`. | Clean. | **No replay-on-reconnect.** A client reconnecting receives only the greeting + future events. Audit fix candidate. |

### 2.4 Operator-disconnect scenario (the asked question)

**"Operator drops Wi-Fi for 5 minutes — do they see anomaly events that fired during that window when they reconnect?"**

**No.**

Three layers of loss:
1. The `LiveEventBus` queue for the operator's WS subscription is dropped immediately on disconnect (`bus.unsubscribe` in the finally).
2. Even before disconnect, if the queue had been filling faster than 64 events the publisher already dropped (no last-event-id, no replay token).
3. The audit trail (`data/audit/trading_audit.jsonl`) is the only persisted record the dashboard exposes — operator must manually scroll the Audit page to see what they missed.

Recovery on reconnect is **manual**: refresh the page, re-poll `/api/portal/halts/active`, `/api/portal/worklist`, `/api/portal/chatops/actions`, scroll `/api/audit-trail`. There is no last-seen-event-id in the WS protocol and no replay endpoint.

### 2.5 Mermaid: settlement → WS (intended vs actual)

```mermaid
sequenceDiagram
    participant LT as LiveTrader
    participant SB as SettlementBus (in-process)
    participant PB as PgEventBus (in-process wrapper)
    participant PG as PostgreSQL (sibyl_events)
    participant L as _PgListener (dashboard process)
    participant LEB as LiveEventBus
    participant WS as /ws/live client

    Note over LT: Settlement happens
    LT->>SB: publish(SettlementEvent)
    SB->>SB: invoke subscribers, persist JSONL retry-queue
    Note right of SB: (Local-only path<br/>operates here)
    LT-->>PB: publish(...) [ONLY if PgEventBus injected]
    PB->>PG: INSERT INTO sibyl_events
    PG-->>L: NOTIFY sibyl_settlement {id} [ONLY if trigger present]
    L->>PG: SELECT payload, producer_id WHERE id=?
    L->>L: skip if self-produced
    L->>SB: _local_bus.publish(event)

    Note over L,LEB: ⚠ NO WIRING from PgEventBus<br/>subscribers into LiveEventBus<br/>for settlement events.

    LEB->>WS: (would broadcast here, but doesn't)
```

### 2.6 Mermaid: kill-switch toggle (write/delete + audit + WS)

```mermaid
sequenceDiagram
    participant U as Operator (browser)
    participant API as POST /api/portal/halt-strategy
    participant FS as data/kill_switches/<s>.halted
    participant AT as AuditTrail (trading_audit.jsonl)
    participant LEB as LiveEventBus
    participant WS as /ws/live client(s)

    U->>API: {strategy, reason}
    API->>FS: halt_file(): Path.write_text(json) [NOT atomic]
    Note right of FS: ⚠ No temp+rename;<br/>partial-write window if<br/>process killed mid-write.
    API->>AT: log_operator_override(...)
    Note right of AT: try/except — silent on failure
    API->>LEB: publish({event: kill_switch_change, halted: true})
    LEB->>WS: send_json(...) per subscriber
    Note over WS: Other browser tabs see live update;<br/>tabs disconnected during this<br/>publish DO NOT see it on reconnect.
    API-->>U: {ok: true, halted: true}

    Note over U,API: Concurrent clear-killswitch path:<br/>Path.rename to .cleared.<ts>;<br/>also rewrites paper_<domain>_state.json<br/>via temp+replace (atomic).
```

## Section 3 — Single Points of Failure (severity-ordered)

### 3.1 CRITICAL — `models/registry.json` vs PG `model_registry` split-brain

- **SPOF**: Two registry backends exist; selection by env var `SIBYL_REGISTRY_BACKEND` (`json` default, `pg` opt-in).
- **Endpoints affected**: `/api/models`, `/api/autopilot`, `/api/equities/performance` (reads metadata), `/api/portal/hover-card?type=model` reads JSON DIRECTLY without going through `ModelRegistry` (`portal_routes.py:2579`). 
- **Blast radius**: a `/api/portal/promote` flow writes to PG via `ChatActions` → consumer applies registry transition. If the consumer is configured `pg` but the dashboard reader is `json`, the Models page shows stale status until the next JSON sync. The hover-card always reads JSON regardless of backend, guaranteeing drift on PG-backed deployments.
- **Monitored?** No. There is no consistency check between `models/registry.json` and PG `model_registry`.
- **Recovery**: `scripts/migrate_json_to_pg.py` (one-shot per CLAUDE.md). Operator must know to run it.

### 3.2 CRITICAL — Halt file write is not atomic

- **SPOF**: `strategy_kill_switch.py:144` does `Path.write_text(json.dumps(payload, indent=2))` directly. No temp+rename.
- **Blast radius**: SIGTERM/OOM during a halt-strategy POST can leave a 0-byte or partially-written `.halted` file. `is_halted` (`strategy_kill_switch.py:133`) returns True on existence — partial file is treated as halted, which is fail-safe. But the JSON read by `decision_support.list_active_halts` may fail to parse, causing the recovery checklist + reason to be missing in the dashboard's HaltCard.
- **Monitored?** No.
- **Recovery**: operator manually deletes the corrupt file from `data/kill_switches/`.

### 3.3 HIGH — `data/audit/trading_audit.jsonl` mid-line crash

- **SPOF**: AuditTrail writes via `self._fd.write(line) → flush() → fsync()` under a lock (`audit_trail.py:112-116`). Each line is one event; partial lines are possible if the process is SIGKILL'd between `write` and `flush`.
- **Blast radius**: `read_audit_trail` (`portal_routes.py:309-312`) catches `JSONDecodeError` per line and skips — a partial line is lost silently. `/api/portal/risk-gates` walks at most 2000 lines; one bad line means missing a `RISK_CHECK` event for trip-state derivation.
- **Monitored?** No metric for skipped lines.
- **Recovery**: file is append-only; rotate/truncate manually if corruption accumulates.

### 3.4 HIGH — Shared PG pool exhaustion (`max_connections=5`)

- **SPOF**: `db.py:85` `SibylDatabaseConfig.max_connections: int = 5`. The dashboard process opens additional dedicated connections beyond the pool: `ChatActionsListener` (1), `PgEventBus` publisher (1) + listener (1) + reader (1) = 4 connections **outside** the pool, plus the 5-connection pool itself = 9 connections per dashboard process minimum.
- **Blast radius**: Concurrent DB-touching endpoints (`/api/portal/festina/details` opens its own connection, `/api/db-health` queries 4 pools, `/api/portal/lessons`, `/api/portal/chatops/actions`) can saturate the 5-connection pool under burst load. `_try_pg()` for workspaces probes `SELECT 1` every workspace-list request — adds pool pressure on settings page hit.
- **Monitored?** Yes — `/api/db-health` exposes `_total.{max_connections, used_connections}`. Cached 30s; not alerted.
- **Recovery**: bump `DB_MAX_CONNECTIONS` env (CLAUDE.md says "ensure max_connections >= 23 + headroom").

### 3.5 HIGH — `LiveEventBus` is single-thread per process; slow consumer drops events

- **SPOF**: `LiveEventBus.publish` iterates subscribers serially (`portal_routes.py:174-181`); if a subscriber's queue is full (64 events), `put_nowait` raises `QueueFull` and the event is silently dropped for that subscriber.
- **Blast radius**: A browser tab that froze (devtools paused, GC pause, network blip) misses events. Operator never sees the missed event — no metric, no log.
- **Monitored?** No.
- **Recovery**: refresh the browser tab.

### 3.6 MEDIUM — `/tmp/sibyl-dx/*.json` IPC tmpfs

- **SPOF**: `/tmp` is tmpfs on most Linux setups → wiped on reboot.
- **Blast radius**: After NucBox reboot, IPC files are absent until each writer re-creates them. The dashboard correctly classifies missing-required (heartbeat, contract_edges, portfolio_greeks, options_chain, options_market_data) vs missing-conditional (halt, vol_regime, vol_arb_status, hedge_weights, metrics — explicit `missing_reason` for each). No false-red on conditional misses post-audit (`ops_dashboard.py:528`).
- **Monitored?** Yes — `/api/ipc` flags `stale_files` count; staleness thresholds are per-file (60s heartbeat, 600s edges, 480s options_chain, 1500s options_market_data — match writer cadences).
- **Recovery**: writers self-heal on next cycle.

### 3.7 MEDIUM — Concurrent paper-state writers

- **SPOF**: Each domain trader writes `data/paper_<domain>_state.json` independently. Writes to **distinct** files have no contention. **Same-file concurrent write** would happen if two trader instances ran for the same domain — possible during a redeploy or systemd restart race.
- **Blast radius**: Paper-state writes use `tmp.with_suffix(".json.tmp"); tmp.replace(path)` in `strategy_kill_switch.clear_halt` (atomic) but the trader's own state writer's atomicity is **not visible from the dashboard reader**. If the trader writes non-atomically, the dashboard's parse failure causes that domain to be invisible (`_parse_paper_state` returns None → row dropped from `read_paper_states`).
- **Monitored?** No (but `/api/processes` would flag a stale or dead trader within 120s).

### 3.8 LOW — `LiveEventBus` is NOT shared across uvicorn workers

- **SPOF**: `_BUS` is a module-level singleton (`portal_routes.py:201`). Each worker process gets its own bus. The `_bg_app_factory` runs single-process by default.
- **Blast radius**: If someone runs `uvicorn ... --workers N`, halt-strategy from worker A doesn't reach `/ws/live` clients pinned to worker B. **Mitigated** by the chat_actions PG NOTIFY listener (every worker subscribes to PG, so chat-action state changes do fan out cross-worker), but kill-switch / approve-rec / scrape-completed events are in-process only.
- **Monitored?** No. Multi-worker deployment would silently break.
- **Recovery**: stay single-worker (current default) or front with sticky-session LB.

## Section 4 — Doc-vs-Code Drift

1. **`migrations/010_*.py` description in CLAUDE.md** is correct (chat_actions trigger). However, the analogous `sibyl_events` AFTER-INSERT trigger that powers `_PgListener` channels `sibyl_settlement` / `sibyl_cross_domain` is mentioned in CLAUDE.md ("`sibyl_events` has AFTER INSERT trigger for auto `pg_notify()`") but is **not exposed as a dedicated migration file** — likely buried in `001_initial_schema.py` or `003_registries_and_state.py`. The migration list in `migrations/versions/` (12 files) does not contain a file named for this trigger. Recommend extracting it to its own migration for traceability.
2. **CLAUDE.md says `LiveTrader` settlement → `SettlementBus.publish(event)` → `PgEventBus` subscribes**. The actual code (`live_trader.py:152, 1511`) shows `LiveTrader.__init__(settlement_bus: SettlementBus | None)` — there is **no `PgEventBus` injection by default**. The wiring exists only if the orchestrator passes a `PgEventBus`. The only `PgEventBus` instantiation in the dashboard is for `AnomalyToTicketSubscriber` (`ops_dashboard.py:2519`); that bus does not bridge into `LiveEventBus`. **Settlement events do not reach `/ws/live` in current configuration.** This is the most consequential drift between docs and reality.
3. **Two `DashboardDataReader` instances per process** — one in `create_app()` (`ops_dashboard.py:1493`), one in `build_router()` (`portal_routes.py:743`). Each maintains independent `_cache` dicts. CLAUDE.md describes the dashboard as a single-reader system. Effect: brief disagreements between `/api/risk` and `/api/portal/halts/active` of up to 2.0 seconds (TTL).
4. **`_VALID_DOMAINS` in `_read_autopilot_state` (`ops_dashboard.py:1393`) hardcodes 7 domains** but registers no equities-options or VRP entries that exist in `_PAPER_STATE_REGISTRY` (`ops_dashboard.py:35`). Autopilot view will not show production/shadow rotations for VRP or any domain added later without code edit.
5. **CLAUDE.md lists 191 systemd units (113 services + 78 timers).** Dashboard endpoints subprocessing systemctl (`/api/options/status`, `/api/ingestion/status`) only probe two specific units. Many other units (festina-backfill/run/execute/uw-scoring/v7-bootstrap, sibyl-retrain-equities, etc.) have no dashboard surface — operator would learn of failure only via worklist's `read_process_health` (which itself only enumerates paper-state-backed traders via PID files).
6. **`/api/portal/risk-gates` derives `currently_tripped` from the audit trail** — but the 6-layer hierarchy in CLAUDE.md is `KillSwitch → PositionLimits → LiquidityGate → FeatureHealth → CVaRGate → DriftGate`. The endpoint's hardcoded layer list at `portal_routes.py:1367` matches but **excludes** `PredictionQualityGate` (the pre-signal chokepoint mentioned in the same CLAUDE.md section). PQG-driven blocks are invisible on the risk-gates strip.
7. **Hover-card model lookup bypasses `ModelRegistry`** (`portal_routes.py:2579`) — opens `models/registry.json` directly. Inconsistent with `/api/models` which respects `SIBYL_REGISTRY_BACKEND`.
8. **`ChatActionsListener` startup is wrapped in a top-level try/except that swallows the failure** (`ops_dashboard.py:2470-2473`). On PG outage at startup, the listener never starts, the dashboard logs a warning, and the operator gets no further visibility — there is no `/api/portal/listener-health` endpoint to confirm the listener is alive.

## Section 5 — Data Integrity Posture (operator-facing summary)

**What an operator can rely on.** The read-only data plane is built defensively: every endpoint catches its own exceptions and returns shape-compatible empty payloads (`{halts: []}`, `{models: []}`, `{lessons: []}`) rather than 500-ing the dashboard. The mtime+TTL caching in `DashboardDataReader._cached_read` means a stale source serves last-known values for up to 2 seconds, which is faster than a polling cycle. Halt enumeration was unified across `/api/risk` and `/api/portal/halts/active` to a single `decision_support.list_active_halts` call (post-audit fix), so the topbar HALTS count, the worklist, and the HaltCard are guaranteed consistent within a TTL window. Append-only audit logging via `AuditTrail.get_instance()` with per-line `fsync` makes the audit trail forensically reliable. Mutations (`halt-strategy`, `clear-killswitch`, `approve-rec`, `promote`, `deprecate`) all log to the audit trail in best-effort try/except and broadcast a `LiveEventBus` event on success.

**What an operator should NOT rely on.** The `/ws/live` channel is **not** a complete view of system state. (a) It is process-local — multi-worker deployment would silently fragment the bus. (b) It has no replay-on-reconnect; a 5-minute Wi-Fi drop loses every event in that window with no token to reclaim them. (c) **Settlement events do not flow into `LiveEventBus`** — the wiring CLAUDE.md describes from `LiveTrader → SettlementBus → PgEventBus → dashboard subscribers` exists for the `AnomalyToTicketSubscriber` path (writes research tickets) but never bridges into the WS bus. Operators relying on real-time fill notifications via the dashboard are flying blind; the only fill record visible from the dashboard is the audit-trail tail, polled at the operator's manual refresh cadence. The model registry is split between `models/registry.json` (file) and PG `model_registry` (table) with the active backend picked by env var; the hover-card always reads JSON regardless of backend, so a pure-PG deployment will see drift between `/api/models` and the hover-card model panel. Halt-file writes are not atomic — a SIGKILL during halt-strategy can leave a corrupt JSON that `is_halted` still reports as halted (fail-safe) but for which the dashboard cannot show the reason. Promote/deprecate buttons do NOT directly mutate the registry — they enqueue chat actions; if the chat-ops consumer is dead, the action sits forever in PG with no dashboard surfacing of consumer-liveness.

**Top 3 fixes that would most improve integrity.**
1. **Wire settlement events into `LiveEventBus`.** Either inject a `PgEventBus` into `LiveTrader` and add a subscriber that calls `LiveEventBus.publish_sync` in the dashboard's startup hook, OR have a thin "settlement-fan-out" subscriber on the dashboard's existing `PgEventBus` (already started for anomaly-to-ticket). Closes the largest doc-vs-code gap and gives operators real-time fill awareness.
2. **Add a last-event-id WS replay protocol.** On `/ws/live` connect, accept a `?since=<event_id>` query and replay matching `sibyl_events` rows before going live. Combined with bumping `LiveEventBus.QUEUE_MAX` from 64 to 256 + a `slow_consumer_dropped_total` counter exposed via Prometheus, this fixes both the disconnect-loss and the slow-consumer-silently-drop modes in one stroke.
3. **Make halt-file writes atomic + add a dashboard `/api/portal/listener-health` endpoint.** Use `tmp.write_text(...); tmp.replace(path)` in `halt_file` (matches the pattern already in `clear_halt`'s paper-state writer), and surface ChatActionsListener + PgEventBus liveness via a dedicated endpoint so operators can spot a silent-PG-drop without having to grep `journalctl`.

---

**Files referenced (absolute paths):**
- `/Users/dro/rice/sibyl/src/sibyl/monitoring/ops_dashboard.py`
- `/Users/dro/rice/sibyl/src/sibyl/monitoring/portal_routes.py`
- `/Users/dro/rice/sibyl/src/sibyl/monitoring/decision_support.py`
- `/Users/dro/rice/sibyl/src/sibyl/monitoring/audit_trail.py`
- `/Users/dro/rice/sibyl/src/sibyl/monitoring/strategy_kill_switch.py`
- `/Users/dro/rice/sibyl/src/sibyl/learning/settlement_bus.py`
- `/Users/dro/rice/sibyl/src/sibyl/learning/pg_event_bus.py`
- `/Users/dro/rice/sibyl/src/sibyl/learning/anomaly_to_ticket.py`
- `/Users/dro/rice/sibyl/src/sibyl/chat_ops/notify_listener.py`
- `/Users/dro/rice/sibyl/src/sibyl/execution/live_trader.py`
- `/Users/dro/rice/sibyl/migrations/versions/010_chat_actions_notify.py`
- `/Users/dro/rice/sibyl/src/sibyl/db.py`
- `/Users/dro/rice/sibyl/src/sibyl/constants.py`
