# MCP Server

A [FastMCP](https://github.com/jlowin/fastmcp) stdio server (`FastMCP("sibyl")`) that wraps the ops-portal HTTP API at `:8271` so OpenClaw sessions (and any MCP-aware client) can read trading state and trigger approvals over typed tools instead of scraping HTML. Every tool is a thin authenticated proxy to a `/api/*` route — no business logic lives here, only the auth perimeter, a few computed tools that read on-disk state, and generic escape hatches for routes that don't yet have a first-class wrapper.

## Architecture

```
  OpenClaw / Claude session
        │  (stdio, JSON-RPC — MCP)
        ▼
  sibyl-mcp  (server.py, FastMCP "sibyl")
        │  Authorization: Bearer <SIBYL_DASHBOARD_TOKEN>
        │  X-API-Key:     <SIBYL_DASHBOARD_OPENCLAW_KEY>  (ADMIN role)
        ▼  httpx.AsyncClient → SIBYL_MCP_BASE_URL (default http://localhost:8271)
  Ops-portal HTTP API  (sibyl.monitoring.ops_dashboard / portal_routes)
        │
        ├─ /api/*            (status, risk, trades, models, …)
        └─ /api/portal/*     (lessons, playbooks, chatops, promote, …)
```

Transport is **stdio** — registered in `openclaw.json` under `mcp.servers.sibyl`, launched as the `sibyl-mcp` console entry point (`sibyl.mcp.server:main`). All HTTP requests carry **two** headers: a shared Bearer perimeter token and an ADMIN-scoped OpenClaw role key. Reads use `_get()`; writes use `_post()`; both `raise_for_status()` so portal errors surface as exceptions rather than silent failures.

## Tool Surface

Tools group into four bands (mirrored by `# ───` section comments in `server.py`):

| Band | Examples | Purpose |
|------|----------|---------|
| **Read** | `sibyl_status`, `sibyl_risk`, `sibyl_risk_report`, `sibyl_risk_gates`, `sibyl_strategies`, `sibyl_recent_trades`, `sibyl_trading`, `sibyl_models`, `sibyl_data_freshness`, `sibyl_research_queue`, `sibyl_lessons`, `sibyl_recent_lessons`, `sibyl_playbooks`, `sibyl_trajectory_search`, `sibyl_chatops_actions`, `sibyl_recommendations`, `sibyl_ipc`, `sibyl_processes`, `sibyl_portfolio_greeks`, `sibyl_supervisor`, `sibyl_audit_trail`, `sibyl_autopilot`, `sibyl_festina`, `sibyl_db_health`, `sibyl_{equities,crypto}_performance` | Pure GETs against `/api/*` and `/api/portal/*`. `sibyl_status` is the single most useful "what's Sibyl doing now" tool. |
| **Write (ADMIN-scoped)** | `sibyl_resolve_chatops_action`, `sibyl_request_halt`, `sibyl_clear_killswitch`, `sibyl_approve_recommendation`, `sibyl_request_promote`, `sibyl_request_deprecate`, `sibyl_write_lesson`, `sibyl_run_scraper`, `sibyl_llm_ask` | State-mutating POSTs. `request_promote` / `request_deprecate` do **not** touch the registry directly — they queue a chat-action for Telegram confirmation (or `sibyl_resolve_chatops_action`). |
| **Escape hatches** | `sibyl_get`, `sibyl_post`, `sibyl_list_routes` | Generic GET/POST against any portal path (must start with `/`) so a newly-shipped endpoint is reachable immediately. `sibyl_list_routes` reads `/openapi.json` for discovery. |
| **Computed** | `sibyl_signal_explain`, `sibyl_lessons_search`, `sibyl_risk_postmortem` | Compose portal endpoints with on-disk / vector state (see below). |

### Computed tools

| Tool | Source it reads | Notes |
|------|-----------------|-------|
| `sibyl_signal_explain(contract_id)` | `signal_registry.json` on disk (`SIBYL_SIGNAL_REGISTRY`) | Per-expert edge breakdown for one contract; returns `found=False` + `registry_age_seconds` when absent/stale rather than erroring. |
| `sibyl_lessons_search(query, k, …)` | LanceDB sidecar via `sibyl.learning.lessons_vector.{search,health_check}` | k-NN over `data/lessons_vector.lance`; surfaces an `embeddings` health block (`ok` / `embed_down` / `lancedb_missing` / `empty` / `stale`) so callers can fall back to PG-backed `sibyl_lessons` when the search layer is degraded. |
| `sibyl_risk_postmortem(window_minutes, strategy)` | 5 portal endpoints | Bundles `kill_switch_trip` audit events, active halts, current risk-gate state, recent trades, and a status snapshot. Each sub-fetch fails soft (`{"error": …}`) so one outage doesn't void the bundle. |

## Component Table

| File / Module | Purpose |
|---------------|---------|
| `server.py` | The entire server: `FastMCP("sibyl")` instance, 42 `@mcp.tool()` definitions across read/write/escape-hatch/computed bands, `_load_env_file()` secret resolution, `_client()` / `_get()` / `_post()` HTTP helpers, and `main()` (the `sibyl-mcp` console entry point, `mcp.run()` on stdio). |

## Operative Knobs & Gotchas

### Auth — both secrets required

`_client()` raises `RuntimeError` (no silent 401) unless **both** are present:

| Env var | Role |
|---------|------|
| `SIBYL_DASHBOARD_TOKEN` | Bearer perimeter token (shared). Sent as `Authorization: Bearer …`. |
| `SIBYL_DASHBOARD_OPENCLAW_KEY` | ADMIN-scoped role key (OpenClaw-only). Sent as `X-API-Key`. **ADMIN role → write tools can mutate state.** |

If either is missing from the process env, `_load_env_file()` reads them from the systemd `EnvironmentFile` at **`/etc/sibyl/env`** (only those two keys). A non-root caller that can't read that file hits a `PermissionError`, swallowed silently — the operator must then supply the secrets via the `openclaw.json` env block.

**Secret-leak gotcha (load-bearing):** `_load_env_file()` deliberately **returns a dict** instead of mutating `os.environ`. The pre-fix version used `os.environ.setdefault`, which leaked prod dashboard secrets into *any* test process that imported `sibyl.mcp.server` — caught by ADR-006 §C11 bisection (2026-05-25) when `test_paper_equities_pipeline` schema tests failed because `auth_enabled()` saw the leaked key. Do not reintroduce `os.environ` mutation at import time.

### Connection knobs

| Env var | Default | Effect |
|---------|---------|--------|
| `SIBYL_MCP_BASE_URL` | `http://localhost:8271` | Ops-portal base URL (trailing slash stripped). |
| `SIBYL_MCP_TIMEOUT` | `10` | Per-request httpx timeout, seconds (float). |
| `SIBYL_SIGNAL_REGISTRY` | `/home/sibyl/sibyl/data/signal_registry.json` | Path `sibyl_signal_explain` reads. |

### Other gotchas

- **Promotions don't mutate the registry.** `sibyl_request_promote` / `sibyl_request_deprecate` only queue a chat-action awaiting Telegram (or MCP) confirm — preserving the ADR-005 sign-off asymmetry. The chat-ops consumer applies the registry transition on confirm; `expires_in_seconds` defaults to `900`.
- **`sibyl_run_scraper` is server-side rate-limited** to 1 run per source per 5 minutes; a second call inside the window returns HTTP 429.
- **Verdict/action validation is client-side too:** `verdict` must be `"confirm"`/`"deny"`, recommendation `action` must be `"approve"`/`"reject"` — bad values raise `ValueError` before any HTTP call.
- **`sibyl_get` / `sibyl_post` paths must start with `/`** (validated). `sibyl_post` is ADMIN-scoped — prefer the named write tools when one exists.

## See also

- CLAUDE.md → Module Map, `src/sibyl/mcp/` row ("MCP server exposing ops-portal API to OpenClaw / Claude sessions").
- `docs/KEY_CLASSES.md` for the wider portal/chat-ops surface (`portal_routes.py`, `sibyl.chat_ops`, `sibyl.learning.lessons` / `playbook_store` / `lessons_vector`) that these tools front.
