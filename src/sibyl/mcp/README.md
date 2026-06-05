# MCP Server

Sibyl's MCP (Model Context Protocol) server. It wraps the ops-portal HTTP API at `:8271` as stdio-transport MCP tools so OpenClaw sessions (and any MCP-aware client) can read trading state and trigger approvals without scraping HTML.

## Components

| Module | Purpose |
|--------|---------|
| `server.py` | The whole server. Builds a `FastMCP("sibyl")` instance and registers ~40 `@mcp.tool()` async tools that proxy GET/POST calls to the dashboard portal API. Exposes read tools (status, risk, recent trades, models, lessons, playbooks, festina, autopilot, greeks, db health, …) plus write/approval tools (`sibyl_request_halt`, `sibyl_clear_killswitch`, `sibyl_resolve_chatops_action`, `sibyl_approve_recommendation`, `sibyl_request_promote/deprecate`, `sibyl_write_lesson`, `sibyl_run_scraper`, `sibyl_llm_ask`) and generic `sibyl_get`/`sibyl_post` escape hatches. |

## Notes

- **Auth** requires both `SIBYL_DASHBOARD_TOKEN` (Bearer perimeter token) and `SIBYL_DASHBOARD_OPENCLAW_KEY` (ADMIN-scoped role key). Both are read from process env, else from the systemd EnvironmentFile `/etc/sibyl/env` (returned as a dict — never mutated into `os.environ`, to avoid leaking prod secrets into importing test processes).
- Config: `SIBYL_MCP_BASE_URL` (default `http://localhost:8271`), `SIBYL_MCP_TIMEOUT` (default 10s).
- Registered as the `sibyl-mcp` console entry under `mcp.servers.sibyl` in `openclaw.json`.
