# Sibyl Dashboard Audit — Summary & Punch List

**Date:** 2026-05-02
**Subject:** sibyl.oldham.io (Cloudflare Tunnel → FastAPI Ops Dashboard, port 8271)
**Scope:** 67 HTTP endpoints + 1 WebSocket across `portal_routes.py` (2,759 LOC) + `ops_dashboard.py` (2,552 LOC); 12 user-facing HTML pages; 4 backing PG tables + 9 paper-state JSON files + 1 IPC tmpfs stream.
**Workstreams:** 8 (W1 expert panel + W2 security + W3 code review + W4 data flow + W5 test gap closure + W6 API contract + W7 frontend smoke + W8 synthesis).

---

## Headline

**The dashboard is operationally healthy at the live layer** — all 12 pages, 21 static assets, 10 API endpoints, and `/ws/live` pass smoke (W7); 84 new tests pass (W5); SQL is parameterized; no hardcoded secrets; auth fail-closes correctly.

**But it has 3 issues an external auditor would consider blockers** for a system that controls live trading:

1. **A working XSS chain that exfiltrates the ADMIN API key** (CSP `unsafe-inline` × audit.html unescaped columns × loose `strategy` charset on `/halt-strategy`). One stored XSS payload halts active trading or promotes a malicious model.
2. **The settlement → `/ws/live` pipeline that the docs describe doesn't exist in code.** `LiveTrader` defaults to a plain `SettlementBus` with no `PgEventBus` injection; the dashboard's `PgEventBus` only feeds research tickets, never bridging into the live event bus. **Operators get zero real-time fill notifications** despite the page being built around that promise.
3. **Halt file writes are non-atomic** (`Path.write_text` direct, no temp+rename), which means a kill-switch toggle race can leave halted state cleared when the operator intended halted.

Plus a **silent regression time-bomb**: 4 `@app.on_event("startup"|"shutdown")` decorators are deprecated in FastAPI and will silently no-op once the pin floats past the removal point — at which point `ChatActionsListener` and `AnomalyToTicketSubscriber` stop starting and the only signal is "polling fallback with no warning."

---

## CRITICAL (5 findings)

| # | Finding | Files | Source | Fix |
|---|---|---|---|---|
| C1 | **Stored XSS chain → API key exfiltration** | `ops_dashboard.py:1577-1619` (CSP) + `static/portal/widgets/table.js` default-render path + `static/portal/pages/audit.html` columns + `portal_routes.py:840` (halt-strategy strategy charset) | W2 CRITICAL + W7 F1 + W2 HIGH | Drop `'unsafe-inline'` from CSP `script-src`. Refactor 11 inline `<script>` blocks to external files (W7 F1 confirms this is the only blocker). Tighten `strategy` regex to `^[a-z0-9_-]{1,40}$`. Add explicit `escapeHtml()` to `DenseTable` default render. |
| C2 | **Grafana sub-path proxy has no FastAPI auth — Cloudflare Access SPOF** | `portal_routes.py` Grafana mount | W2 CRITICAL | Add Bearer + role check to the proxy router; treat Cloudflare Access as defense-in-depth, not single auth layer. |
| C3 | **Settlement → /ws/live pipeline doesn't exist in code** (most consequential doc-vs-code drift) | `live_trader.py:152, 1511` (no `PgEventBus` inject) + `ops_dashboard.py:2519` (`PgEventBus` exists but only feeds `AnomalyToTicketSubscriber`) | W4 §4 finding #2 | Wire `LiveEventBus._BUS.publish()` from `PgEventBus`'s settlement subscriber. One file change (~30 lines). Until fixed, the Live page is showing stale REST polls and operators believe they're seeing real-time fills they aren't. |
| C4 | **Halt file writes are non-atomic; kill-switch toggle race possible** | `strategy_kill_switch.py:144` (write) vs `:178-193` (clear is atomic) | W2 HIGH + W3 HIGH + W4 §3.2 | Mirror the `tmp.write_text + tmp.replace` pattern from `clear_halt`. Asymmetric atomicity is the bug. |
| C5 | **Model registry split-brain — `models/registry.json` vs PG `model_registry`** | `portal_routes.py:2579` (hover-card) + various readers respect `SIBYL_REGISTRY_BACKEND`, hover-card doesn't | W4 §3.1 + §4 finding #7 | Make every reader respect `SIBYL_REGISTRY_BACKEND`. Audit each `models/registry.json` open() call. Or designate ONE source of truth and delete the other. Promote/deprecate today writes to PG via chat_actions but the JSON file is what hover-card shows. |

---

## HIGH (10 findings)

| # | Finding | Files | Source | Fix |
|---|---|---|---|---|
| H1 | **WS subscriber unbounded growth on send failure (slow-consumer DoS)** | `portal_routes.py:2722-2738` | W3 HIGH | Add per-subscriber send timeout; close + unsubscribe on stall. Currently a wedged TLS connection through Cloudflare Tunnel can hold a coroutine + queue indefinitely. |
| H2 | **WS `/ws/live` no replay on reconnect — operator misses events during disconnect window** | `portal_routes.py:165-181` (`LiveEventBus`) — in-memory bounded(64) per-subscriber | W4 §2.4 + W5 (pinned in `TestWebsocketReconnect`) | Add last-event-id query param; backfill from `sibyl_events` table on reconnect. Currently a 5-min Wi-Fi outage = lost anomaly notifications, no metric. |
| H3 | **WS `api_key` in query string — leaked in proxy logs and browser history** | `portal_routes.py:2716` (auth) | W2 HIGH | Drop query-param auth; require header-only via Cloudflare worker that converts cookie → header. SameSite=Strict cookie mirror is already in place (added 2026-05-02). |
| H4 | **WS `/ws/live` does not validate `Origin` — cross-origin WS hijack possible** | `portal_routes.py:2699` | W2 HIGH | Validate `Origin` header against allowlist (`https://sibyl.oldham.io`); close 4403 on mismatch. |
| H5 | **`@app.on_event` deprecated — silent regression on next FastAPI bump** | `ops_dashboard.py:2441, 2475, 2501, 2532` | W3 HIGH | Migrate all 4 to FastAPI `lifespan` context manager. The change is mechanical; the warning is loud now (688 in test runs) but will silently no-op when removed. |
| H6 | **`_compute_metrics` returns `float('inf')` Sortino → invalid JSON** | `ops_dashboard.py:1346-1352, 1369-1373` | W3 HIGH | Replace `float('inf')` with a sentinel string `"inf"` or `None`. JSON.parse breaks in browsers when this is sent — any paper book with no losing trades emits invalid JSON. |
| H7 | **`_cached_read` returns mutable objects; readers write back to cache** | `ops_dashboard.py:121-149` (cache) + `:171-205` (`read_paper_states`) + `:1905` (`read_trading` tags `model_status`) | W3 HIGH × 2 | Return `copy.deepcopy(parsed)` from `_cached_read`, OR refactor callers to never mutate. Currently fields leak across requests. |
| H8 | **`read_audit_trail` reads entire JSONL via `readlines()` then slices** | `portal_routes.py:294-298` | W3 HIGH (mis-flagged MEDIUM) | Reuse the existing `_tail_jsonl` seek-from-end pattern. Audit log grows monotonically; in 6 months this becomes hundreds of MB read on every request. |
| H9 | **`api_portal_festina_details` shells out via `subprocess.check_output` in async handler** | `portal_routes.py:2081-2123` | W3 HIGH + W7 F5 (484ms cold start) | Pre-compute weights, cache to PG, read from cache. Async route handlers must never block the event loop. Hardcoded venv path also fails on Mac dev. |
| H10 | **Stored XSS via worklist `summary` and lesson `summary` fields** | various pages rendering `summary` via `DenseTable` | W2 HIGH | Same fix as C1: extract `escapeHtml()` into shared util; apply in `DenseTable` default render and in any pure-HTML interpolation. |

---

## MEDIUM (12 findings)

| # | Finding | Source |
|---|---|---|
| M1 | CSRF — no token / double-submit on state-mutating ADMIN endpoints (relies entirely on SameSite cookie) | W2 MEDIUM |
| M2 | Path-traversal-adjacent — `strategy` and `workspace` names interpolated into FS paths with weak validation | W2 MEDIUM |
| M3 | LLM `/api/llm/ask` Ollama URL controllable via env var; no allowlist on outbound URL | W2 MEDIUM |
| M4 | No rate limit on `/api/portal/halt-strategy` and `/api/portal/clear-killswitch` | W2 MEDIUM |
| M5 | Info disclosure — server stack traces / paths leak into `error` field on many endpoints | W2 MEDIUM |
| M6 | Bearer token middleware doesn't normalize whitespace — `Bearer  TOKEN` (double space) bypasses comparison | W2 MEDIUM |
| M7 | Two `DashboardDataReader` instances per process (one in `create_app()`, one in `build_router()`) → independent caches → 0–2s drift between sibling endpoints | W4 §4 finding #3 + W3 MEDIUM |
| M8 | `api_db_health` cache lifecycle not thread-safe (concurrent racers can clobber partial dicts) | W3 MEDIUM |
| M9 | `_BearerAuthMiddleware` requires Bearer token even for `/api/status` (which has `require_role(Role.PUBLIC)`) — drift between middleware exempt list and route role | W3 MEDIUM |
| M10 | `ChatActionsListener._open_connection` has no app-level timeout on `LISTEN` query | W3 MEDIUM |
| M11 | `PredictionQualityGate` invisible on `/api/portal/risk-gates` — hardcoded layer list at `portal_routes.py:1367` only covers the 6 standard layers | W4 §4 finding #6 |
| M12 | `latency-stats` route lacks route-level `try/except` (relies entirely on `append_latency_log`'s internal try/except) | W5 Bug 2 (xfailed) |

---

## Doc-vs-Code Drift (CLAUDE.md fixes)

| Drift | Fix |
|---|---|
| `LiveTrader` settlement→PgEventBus wiring described in CLAUDE.md but not actually wired in code | Update CLAUDE.md to reflect actual state, OR fix the code (see C3). |
| Auth opt-out env var documented as `SIBYL_DASHBOARD_AUTH=off` but actual gate is `SIBYL_AUTH_DISABLED=1` (`auth.py:144`) | Update CLAUDE.md + the misleading docstring in `ops_dashboard.py`. |
| Auth header documented as `Authorization: Bearer` but actual is `X-API-Key` | Same fix; update docs. |
| `dashboard_data_reader.py` referenced as a separate file in CLAUDE.md — actually inside `ops_dashboard.py:105-1303` | Update CLAUDE.md module map. |
| PG pool `max_connections=5` per `SibylDatabaseConfig` but CLAUDE.md says "≥23 + headroom" — the dashboard alone needs ~9 (5-pool + 4 listeners/publishers) | Bump default to 23 in `db.py`, OR document the actual needed setting in `.env.example`. |
| `_VALID_DOMAINS` in `_read_autopilot_state` (`ops_dashboard.py:1393`) hardcodes 7 domains; missing equities-options + VRP entries that exist in `_PAPER_STATE_REGISTRY` | Drive both lists from a shared registry constant. |

---

## Positive findings (worth recording so future audits don't re-cover)

- **All SQL is parameterized** — verified across `lessons` (POST `/portal/lessons`), `chat_actions` (resolve), `workspaces` (PUT/DELETE), `festina_runs` reads (W2)
- **Bearer middleware is fail-closed by default** — `SIBYL_DASHBOARD_TOKEN` unset → REFUSES all non-`/health`/`/metrics` with 503 (W7)
- **Path-traversal probes correctly rejected at the live layer** — verified via curl smoke against `/portal/widget/`, `/api/portal/chatops/scrapes/`, `/api/audit-trail` (W7)
- **CSP header IS present** — panel concern resolved; verbatim header captured in W7 §4
- **All 12 pages, 21 static assets, 10 API endpoints, /ws/live PASS smoke** — W7
- **Chat-ops `_safe_source_name` allowlist correctly rejects path-traversal** — only `[alnum-_.]` accepted (W2 LOW)
- **No hardcoded secrets in source** (W2)
- **OpenAPI spec now exists** — `docs/api/portal_openapi.yaml` (66 routes documented, drift detector reports zero drift) (W6)

---

## Top 5 fixes by leverage (operator's priority queue)

If you only do five things from this audit, pick these — each one closes multiple findings:

1. **Drop CSP `unsafe-inline` + extract 11 inline scripts to external files.** Closes C1, H10, much of W2's HIGH XSS surface, and W7's F1. The chain that exfiltrates the ADMIN API key dies entirely.

2. **Wire settlement → LiveEventBus → /ws/live.** Closes C3 (the biggest doc-vs-code drift) and delivers a feature that's documented in CLAUDE.md but currently doesn't exist. ~30-line change in `ops_dashboard.py:2519` to bridge the buses.

3. **Atomic halt writes (mirror `clear_halt`) + add `last-event-id` replay on WS reconnect.** Closes C4 + H2. Both are race conditions that an operator hits in normal use (toggle a halt, drop Wi-Fi).

4. **Migrate `@app.on_event` → FastAPI `lifespan`.** Closes H5 — defuses the silent-regression time bomb. Mechanical refactor (4 decorators → 1 lifespan context manager).

5. **Fix the 2 xfailed bugs (audit-trail dict guard + latency-stats route try/except).** Closes W5 Bug 1 + Bug 2. ~6 lines of code, ROI is high — both are real defects that the new test file pinned.

After those 5, the **architectural recommendation that compounds everything** is **extending the chat_actions Telegram-approval pattern from promote/deprecate to ALL 7 ADMIN-mutating routes** (halt, clear, approve-rec, scrapers/run, workspaces). The infrastructure already exists. It's the single best defense against the API-key-stolen scenario W1 panel called out — even if a key leaks, the attacker still needs the operator's Telegram tap to halt trading or promote a malicious model.

---

## What this audit did NOT do (deferred)

- **No production code fixes applied.** Audit is read-only + new tests + new docs only. The operator decides which fixes to ship and in what order.
- **No new endpoints proposed.** Out of scope per the plan.
- **No Playwright / E2E test installed.** Brief excluded if not already available; it isn't.
- **No PG schema migration check** — the `sibyl_events` AFTER-INSERT trigger that powers `_PgListener` is mentioned in CLAUDE.md but not exposed as a dedicated migration file. Worth a follow-up to extract.
- **No supply-chain dependency audit** — pip + uv lock files weren't reviewed for known-vulnerable versions. Use `pip-audit` or Dependabot for that lane.
- **No load test.** PG pool exhaustion (M11) is theoretical; haven't measured under traffic.

---

## Workstream output index

| # | Workstream | Output | LOC |
|---|---|---|---|
| W1 | Expert panel (Gemini + OpenAI) | `01_expert_panel.md` | 108 |
| W2 | Security scan | `02_security.md` | 256 |
| W3 | Code review | `03_code_review.md` | 262 |
| W4 | Data flow + pipeline integrity | `04_data_flow.md` | 320 |
| W5 | Test gap closure | `05_tests.md` + `tests/unit/monitoring/test_portal_audit_2026-05-02.py` (85 tests, 84 pass, 2 xfail = real bugs) | 149 + 1187 |
| W6 | OpenAPI contract + drift detector | `06_api_contract.md` + `docs/api/portal_openapi.yaml` (66 routes) + `scripts/check_portal_api_drift.py` (zero drift) | 166 + ~1650 |
| W7 | Frontend smoke + curl/jq verification | `07_frontend_smoke.md` | 254 |
| W8 | This synthesis | `00_summary.md` | (this file) |

---

## Verification commands

Re-run the audit's tests + drift detector:

```bash
# Tests pass (84 pass + 2 xfail = real bugs flagged)
uv run pytest tests/unit/monitoring/test_portal_audit_2026-05-02.py -v

# OpenAPI drift detector (currently zero drift)
uv run python scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard

# Live frontend smoke (with dashboard up)
curl -sI http://127.0.0.1:8271/health | head -1
curl -sI http://127.0.0.1:8271/pages/live | head -1
```
