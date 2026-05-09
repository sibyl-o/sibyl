# Comprehensive Frontend / Dashboard Audit Plan — sibyl.oldham.io

## Context

`sibyl.oldham.io` is a Cloudflare-tunneled view onto the local FastAPI Ops Dashboard (port 8271, `src/sibyl/monitoring/ops_dashboard.py` + `portal_routes.py`). It is the **primary operator surface for production trading** — kill-switches, halt approvals, model promote/deprecate, paper trading state, Festina runs, chat-ops Telegram approvals, lessons synthesis, and live event streams all route through it.

Recent expansion added significant surface (chatops Bloomberg-density page 2026-04-25, Festina page 2026-05-01, lessons flywheel 2026-04-26, dashboard rebuild Phase 5 2026-04-29/30, settings page API-key cookie mirror 2026-05-02). Inventory pulled today shows:

- **12 user-facing pages**, **40+ HTTP endpoints**, **1 WebSocket** (`/ws/live`)
- **3-role RBAC** (PUBLIC / ANALYST / ADMIN) with 7 ADMIN-mutating routes (halt, clear, approve-rec, promote, deprecate, workspaces, scraper-run)
- **218 unit tests** across `test_portal_routes.py`, `test_portal_chatops.py`, `test_ops_dashboard.py`, `test_dashboard_e2e_flows.py`, `test_portal_workspaces.py` — strong happy-path coverage
- **Coverage gaps**: 4 endpoints with **zero tests** (`halts/active`, `hover-card`, `festina/details`, `worklist`), 9 endpoints with happy-path-only, **no Playwright/E2E**, **no OpenAPI contract**, **no WS backpressure / reconnect tests**, **no XSS / path-traversal tests** for the widget shell
- **Recent regression-shaped commits**: `0636ef08` (WS auth via cookie + Cloudflare CSP whitelist) and `7d6b03c6` (cookie seeding in tests) shipped fixes without follow-up regression tests

The user wants a **comprehensive multi-agent audit** covering data flow, validity, pipeline integrity, and security — using the expert-panel MCP server plus specialist Claude subagents. The deliverable is a prioritized findings report + closure work for the most critical gaps.

## Out of scope

- Frontend redesign / new features (audit only — don't refactor pages)
- Performance optimization beyond *identifying* hot paths and bottlenecks
- Anything requiring new external services (no Playwright install if not already available)
- The P3A crypto DL training job already running on gmk (separate work, scheduled check at 21:47 today)

## Approach — 7 parallel workstreams + 1 synthesis

W1–W7 run as independent subagents (foreground or background), each producing a written findings report. W8 aggregates by severity and writes a prioritized punch list.

### W1. Expert panel consult — architecture & threat model

Use `mcp__expert-panel__panel_consult` to ask Gemini + OpenAI (Codex) for an architectural review of the dashboard. Brief them with:

- Endpoint inventory (40+ HTTP + WS) grouped by area
- Data source map (PG tables, parquet, JSONL, IPC, DuckDB)
- Auth model (Cloudflare edge + Bearer token + RBAC + CSP)
- Recent rebuild history (Phase 5, 2026-04-29/30)

Ask both models for:

1. Top 5 architectural risks given the surface
2. Most likely data-integrity failure modes (stale state, race conditions, lost events)
3. What an external auditor would consider missing (contract validation, deserialization risks, etc.)
4. Critique of the Cloudflare Tunnel + Bearer auth combo specifically

Output: `docs/audit/dashboard_2026-05-02/01_expert_panel.md`

### W2. Security scan — `security-vulnerability-scanner`

Scope: `src/sibyl/monitoring/portal_routes.py`, `src/sibyl/monitoring/ops_dashboard.py`, and the static page templates under `src/sibyl/monitoring/static/portal/`.

Findings target:

- Path traversal in `/portal/widget/{widget_id}` and `/chatops/scrapes/{source}` (read-from-disk routes that take user input)
- XSS in any HTML route that interpolates query params or audit-trail content
- SSRF in `/api/llm/ask` (does it allow arbitrary URL fetch?)
- Auth bypass paths (env-disabled flags, `SIBYL_DASHBOARD_AUTH=off` semantics)
- Missing CSRF on state-mutating ADMIN routes (SameSite cookie alone is not full coverage)
- localStorage `sibyl-api-key` exfiltration via XSS (CSP claims to block; verify the policy is actually in effect)
- Race conditions in halt-file write/delete (file-system mutations without locks)
- Open WS without origin check (besides Cloudflare edge)

Output: `docs/audit/dashboard_2026-05-02/02_security.md` with each finding labelled CRITICAL / HIGH / MEDIUM / LOW.

### W3. Code review — `code-review-agent`

Scope: same files as W2 plus `src/sibyl/monitoring/dashboard_data_reader.py` and the LiveEventBus implementation (find via `Grep`).

Reviewer focus:

- Bugs (silent except-pass, type-coercion errors, unbounded reads, off-by-one)
- Concurrency issues (PG pool exhaustion, WS broadcast under load, mtime cache races)
- Style drift from the rest of the codebase (comments, error handling)
- Dead code (audited last 30d; anything still unreferenced)

Output: `docs/audit/dashboard_2026-05-02/03_code_review.md`.

### W4. Data-flow + pipeline integrity — `general-purpose` agent

For each of the 40+ endpoints, trace **source → cache → endpoint → frontend consumer → user impact** and document:

- Where the data physically lives (file path, table name, IPC path)
- TTL / staleness threshold
- Failure mode (graceful empty? 500? silent default?)
- Frontend consumer (which page, how often it polls, whether WS pushes invalidate)

Special focus on **the settlement → bus → frontend trace**: settlement bus emits → PgEventBus persists → portal LiveEventBus listener forwards → WS clients see it. Identify single points of failure (what if PG NOTIFY trigger 010 fires but no portal subscriber? what if WS clients miss while disconnected? is there backfill on reconnect?).

Cross-reference against CLAUDE.md / KEY_CLASSES.md to flag drift.

Output: `docs/audit/dashboard_2026-05-02/04_data_flow.md` with a Mermaid diagram per area + a single-points-of-failure summary.

### W5. Test gap closure — `test-generator`

Generate tests for the 4 zero-coverage endpoints (`halts/active`, `hover-card`, `festina/details`, `worklist`) and the 9 happy-path-only endpoints (workspaces 404, latency-stats IO failure, chatops missing-file, etc.). Use the existing `analyst_client` / `admin_client` TestClient fixtures from `tests/unit/monitoring/conftest.py` (verify location during execution).

Also generate WS contract tests:

- Auth-fail path (no API key → 4401 close code)
- Backpressure / queue overflow (slow consumer dropped or delivered late)
- Reconnect-and-replay semantics (does the bus replay missed events from `sibyl_events` table?)

Target: bring portal/dashboard test count from ~218 to ~250+. Tests must hit FastAPI via TestClient (HTTP layer), not call route functions directly.

Output: code in `tests/unit/monitoring/test_portal_audit_2026-05-02.py` + `docs/audit/dashboard_2026-05-02/05_tests.md` summary.

### W6. API contract — `api-documentation-agent`

Generate an OpenAPI 3.1 spec for the portal by reading the route signatures + Pydantic response models. Output:

- `docs/api/portal_openapi.yaml` — the generated spec
- A drift-detector script `scripts/check_portal_api_drift.py` that diffs the spec against the live `/openapi.json` (FastAPI auto-publishes this) and fails CI if endpoints are added/removed without updating the spec
- A list of endpoints whose response shape lacks a Pydantic model (audit risk: response can change silently)

Output: `docs/audit/dashboard_2026-05-02/06_api_contract.md`.

### W7. Frontend smoke + accessibility

Light-weight verification (no Playwright unless already installed):

1. With dashboard running locally on port 8271 (`systemctl --user status sibyl-dashboard`), `curl` each `GET /pages/*` and confirm 200 + non-empty body.
2. `curl -I` each static asset (`/static/css/portal.css`, `/static/js/portal.js`, page-specific JS) — confirm CSP header present, content-type correct.
3. Use the FastAPI auto-doc `/openapi.json` and validate every documented endpoint returns its declared response shape (jq schema check).
4. WS smoke: `wscat` (if available) connect to `/ws/live` with valid + invalid auth; verify expected behavior.
5. Visual check: open every `/pages/*` in a browser, capture any console errors / 404s / empty-state regressions. (Manual; report in writing.)

Output: `docs/audit/dashboard_2026-05-02/07_frontend_smoke.md`.

### W8. Synthesis (final, sequential after W1–W7)

Once W1–W7 finish, aggregate findings into:

- `docs/audit/dashboard_2026-05-02/00_summary.md` — single prioritized punch list, severity-ordered, with file:line references and proposed fixes
- A new memory entry under `~/.claude/projects/-Users-dro-rice-sibyl/memory/` capturing the audit date + headline counts (so future sessions don't re-audit blindly)

## Critical files referenced

| Path | Role |
|---|---|
| `src/sibyl/monitoring/ops_dashboard.py` | Dashboard server (port 8271), 30+ /api/* endpoints, Bearer auth middleware (L1502–1575), CSP middleware (L1577–1619) |
| `src/sibyl/monitoring/portal_routes.py` | 40+ /api/portal/* endpoints, /pages/* fragments (L747), /ws/live WS (L2699), ChatOps + Festina + Lessons + Workspaces + Halts |
| `src/sibyl/monitoring/dashboard_data_reader.py` | Mtime-cached file reader for paper state, allocation, audit trail |
| `src/sibyl/monitoring/static/portal/pages/*.html` | 12 user-facing pages |
| `src/sibyl/monitoring/static/portal/portal.js` | Central JS dispatcher, WS auto-reconnect (L308–346), 5s topbar polling (L39) |
| `src/sibyl/learning/anomaly_to_ticket.py` | LiveEventBus subscriber (anomaly → ticket flow that fan-outs through `/ws/live`) |
| `src/sibyl/db.py` | Shared PG pool (`max_connections=5`); audit tests for pool exhaustion |
| `tests/unit/monitoring/conftest.py` | TestClient fixtures (`analyst_client`, `admin_client`) — reuse, don't recreate |
| `tests/unit/monitoring/test_portal_routes.py` | 35 tests; reference for portal test pattern |
| `tests/unit/monitoring/test_portal_chatops.py` | 48 tests; reference for chatops test pattern |
| `tests/unit/monitoring/test_ops_dashboard.py` | 100 tests; reference for reader pattern |

## Existing utilities to reuse (do NOT rebuild)

- `mcp__expert-panel__panel_consult` — for W1 expert panel
- `mcp__expert-panel__ask_gemini` / `ask_openai` — single-model follow-up if needed
- TestClient fixtures in `tests/unit/monitoring/conftest.py` — for W5 tests
- FastAPI's auto-published `/openapi.json` — basis for W6 contract spec
- Existing `pytest -m integration` lane — for any DB-touching tests

## Verification / definition of done

After all 8 workstreams complete:

1. `docs/audit/dashboard_2026-05-02/` directory contains 8 markdown reports (00_summary + 01..07).
2. `tests/unit/monitoring/test_portal_audit_2026-05-02.py` exists; `uv run pytest tests/unit/monitoring/test_portal_audit_2026-05-02.py -v` passes; total portal/dashboard test count ≥ 250.
3. `docs/api/portal_openapi.yaml` exists; `uv run python scripts/check_portal_api_drift.py` reports no drift.
4. `00_summary.md` punch list aggregates each workstream's CRITICAL+HIGH findings with proposed fixes (no fixes applied — fix decisions are operator's call).
5. New memory entry `project_dashboard_audit_2026-05-02.md` captures audit date + headline counts + link to summary.
6. No production code modified by this audit (read-only + new test files + new docs only). Any code fixes are explicitly tracked as follow-up work, not bundled into this audit.

## Estimated effort

- W1 (expert panel): ~10 minutes async (waiting on model responses)
- W2 (security): 15-20 minutes
- W3 (code review): 15-20 minutes
- W4 (data flow): 20-30 minutes (largest; hand-traces every endpoint)
- W5 (tests): 30-45 minutes (writing real tests + verifying they pass)
- W6 (API contract): 15-25 minutes
- W7 (frontend smoke): 10-15 minutes
- W8 (synthesis): 10 minutes

Total ≈ 2-3 hours wall clock with good parallelization, since W1–W7 are independent.
