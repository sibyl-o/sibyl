# Tools

Standalone **MCP (Model Context Protocol) servers** that extend a Claude Code session with capabilities Claude can't reach natively: a bridge to external LLMs and a read-only Public.com brokerage interface. Each is its own `uv` project (own `pyproject.toml` / lockfile), run over stdio — **not** part of the importable `sibyl` package and distinct from `scripts/` (one-off operational Python).

## Component Table

| File / Module | Purpose |
|---------------|---------|
| `mcp-expert-panel/server.py` | FastMCP server `"expert-panel"`: bridges Claude Code to Gemini and OpenAI via raw REST (no SDK). Tools: `ask_gemini`, `ask_openai`, `panel_review`, `panel_consult`. |
| `mcp-expert-panel/pyproject.toml` | Project metadata (`mcp[cli]>=1.0.0`, `httpx>=0.27.0`); `expert-panel = "server:main"` console script. |
| `mcp-public/server.py` | FastMCP server `"public"`: read-only Public.com brokerage interface (portfolio, market data, options chains/greeks, pre-trade preflight) via the `publicdotcom-py` SDK. 16 tools across 3 tiers. |
| `mcp-public/pyproject.toml` | Project metadata (`mcp[cli]>=1.0.0`, `publicdotcom-py>=0.1.10`); `mcp-public = "server:main"` console script. |

## tools/ vs scripts/

`tools/` holds **long-lived MCP servers** — each a self-contained `uv` project, launched by the Claude Code MCP runtime and spoken to over stdio JSON-RPC. They are **not** imported by `sibyl` and don't run in the trading pipeline. `scripts/` holds one-off operational Python invoked directly (`uv run scripts/foo.py`). A `tools/` entry is a persistent server exposing `@mcp.tool()` functions; a `scripts/` entry is a single program you run and exit.

## Architecture / Data Flow

Both servers use FastMCP, run `mcp.run(transport="stdio")` from `main()`, and are launched per the docstring incantation:

```
uv run --directory /path/to/<server> python server.py
```

```
   Claude Code session
        │  (stdio JSON-RPC, MCP)
        ├──────────────────────────────┐
        ▼                              ▼
  expert-panel server            public server
   server.py (FastMCP)            server.py (FastMCP)
        │                              │
   httpx (raw REST)              publicdotcom-py SDK
        │                              │ (lazy singleton,
   ┌────┴─────┐                        │  double-checked lock)
   ▼          ▼                        ▼
 Gemini    OpenAI                Public.com API
 REST      Chat Completions      (read-only: portfolio,
 (v1beta)  (/v1)                  quotes, options, preflight)
```

### expert-panel

- `ask_gemini` / `ask_openai` hit a single model; `panel_review` (code review) and `panel_consult` (Q&A) `asyncio.gather` **all configured** models in parallel and merge the responses into one markdown block.
- "Configured" is decided by `_available_models()`: a model is included only if its API key env var is set. Claude Code itself is the Claude perspective — **no Anthropic API calls are made**, by design.

### public

- Single lazily-initialized `AsyncPublicApiClient` singleton, guarded by an `asyncio.Lock` (double-checked locking) — created on first tool call, never re-created.
- Tools are grouped in three tiers in the source: **Tier 1 Portfolio & Account** (`get_portfolio`, `get_balance`, `get_order_status`, `get_open_orders`, `get_fills`, `get_history`, `health_check`), **Tier 2 Market Data** (`get_quote`, `get_quotes`, `get_options_chain`, `get_option_greeks`, `get_expirations`, `list_instruments`), **Tier 3 Pre-Trade Analysis** (`preflight_order`, `preflight_credit_spread`, `preflight_debit_spread`).
- **Read-only by contract** — no order-execution tool exists; preflight tools estimate cost/fees/margin *without placing* an order. Place real orders through Sibyl's trading pipeline or the Public.com UI.

## Operative Env Vars / Knobs / Gotchas

**expert-panel** (`server.py`):

| Var / Const | Value | Effect |
|-------------|-------|--------|
| `GEMINI_API_KEY` | env (required for Gemini) | Unset → `ask_gemini` returns `"[ERROR] GEMINI_API_KEY not set"`; excluded from panel tools. |
| `OPENAI_API_KEY` | env (optional) | Unset → `ask_openai` returns `"[ERROR] OPENAI_API_KEY not set"`; excluded from panel tools. |
| `GEMINI_DEFAULT` | `"gemini-2.5-flash"` | Default Gemini model (`GEMINI_API_BASE` = `…/v1beta`). |
| `OPENAI_DEFAULT` | `"o3-mini"` | Default OpenAI model (`OPENAI_API_BASE` = `…/v1`). OpenAI uses `max_completion_tokens`. |
| `max_tokens` | `8192` | Per-call cap on both bridges. |
| (httpx timeout) | `120.0`s | Per external API call. |

- With neither key set, `panel_review` / `panel_consult` return `"[ERROR] No external models configured. Set GEMINI_API_KEY and/or OPENAI_API_KEY."` — they do not raise.

**public** (`server.py`):

| Var / Behavior | Value | Effect |
|----------------|-------|--------|
| `PUBLIC_API_SECRET` | env (required) | Missing (with account id) → `_get_client()` raises `RuntimeError("PUBLIC_API_SECRET and PUBLIC_ACCOUNT_ID must be set")`. |
| `PUBLIC_ACCOUNT_ID` | env (required) | Same as above. |
| `ApiKeyAuthConfig.validity_minutes` | `15` | API-secret session validity window. |
| `_infer_instrument_type` | dash → `CRYPTO`, else `EQUITY` | `BTC-USD`/`ETH-USD` are crypto; everything else treated as EQUITY (covers stocks/ETFs/indices). |
| `get_history` `days_back` | clamped `1..365` | Out-of-range values are clamped, not rejected. |
| `get_fills` `limit` | `20` default | Recent fills cap. |
| `list_instruments` | first `50` only | And `type_filter="BOND"` is unsafe — "BOND type has a known SDK parsing bug; avoid it." |

- Public.com is **commission-free**: preflight tools report `"(commission-free)"` and fills show `$0` commission.
- Money is formatted for **display** here (`_dec` = 2dp dollars, `_pct` = signed %); this is the human-facing MCP surface, *not* the cents-integer accounting path used by the core trading system.

## See Also

- CLAUDE.md **Module Map** — `src/sibyl/mcp/` is the *in-package* MCP server (ops-portal API for OpenClaw / Claude sessions); the servers here are separate stdio tools.
- `docs/KEY_CLASSES.md` — full class catalog.
- Server docstrings carry the canonical `uv run --directory … python server.py` launch line and the exact env-var list.
