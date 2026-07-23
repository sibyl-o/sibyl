# Tools

Standalone **MCP (Model Context Protocol) servers** that extend a Claude Code session with capabilities Claude can't reach natively: a bridge to external LLMs and a read-only Public.com brokerage interface. Each is its own `uv` project (own `pyproject.toml` / lockfile), run over stdio — **not** part of the importable `sibyl` package and distinct from `scripts/` (one-off operational Python).

## Component Table

| File / Module | Purpose |
|---------------|---------|
| `mcp-expert-panel/server.py` | FastMCP server `"expert-panel"`: bridges Claude Code to **7 non-Claude frontier models** (Gemini, OpenAI, Grok, DeepSeek, GLM, Kimi, Mistral) via raw REST/httpx (no SDK). Defaults to the strongest model + max thinking per leg. Tools: `ask_{gemini,openai,grok,deepseek,glm,kimi,mistral}`, `panel_consult`, `panel_review`, `panel_status`. |
| `mcp-expert-panel/pyproject.toml` | Project metadata (`mcp[cli]>=1.0.0`, `httpx>=0.27.0`); `expert-panel = "server:main"` console script. Self-contained `[tool.pytest.ini_options]` so `test_server.py` runs without the repo-root addopts. |
| `mcp-expert-panel/check_frontier_models.py` | Frontier-audit CLI: queries each provider's `/models` endpoint (keys via the same `.env` bridge) and flags any pinned `*_DEFAULT` that drifted behind its flagship family. Run `uv run python tools/mcp-expert-panel/check_frontier_models.py`. Advisory, read-only. |
| `mcp-expert-panel/test_server.py` | Unit tests for the pure helpers + streaming client (fake-SSE over `httpx.MockTransport`, no network): SSE parsing, error-shape classification, truncation warnings, reasoning-gate defaults. |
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
        ├────────────────────────────────────┐
        ▼                                    ▼
  expert-panel server                  public server
   server.py (FastMCP)                  server.py (FastMCP)
        │  httpx (raw REST, no SDK)          │  publicdotcom-py SDK
        │                                    │  (lazy singleton, 2× lock)
        │                                    ▼
        │                              Public.com API
        │                              (read-only: portfolio,
        │                               quotes, options, preflight)
        ▼
   3 client paths → 7 non-Claude models (strongest + max thinking each):
     _gemini_respond       → Gemini   REST v1beta :generateContent  (thinkingLevel=high)
     _openai_respond       → OpenAI   /v1/responses                 (reasoning.effort=xhigh)
     _chat_compat_respond  → Grok · DeepSeek · GLM · Kimi · Mistral (shared /chat/completions)
          each leg injects its OWN reasoning param via extra_body, gated to its model id
          so nothing leaks to a sibling leg that would 400 on it
```

### expert-panel

- `ask_<provider>` hits a single model; `panel_review` (code review) and `panel_consult` (Q&A) `asyncio.gather` **all configured** legs in parallel and merge the responses into one markdown block. One leg failing or 400-ing never fails the panel — it returns an `[ERROR] …` string in its own slot.
- "Configured" is decided by `_available_models()`: a leg is included only if its API key env var is set. Keys resolve from a repo-root `.env` (the `_load_env_keys()` bridge loads the names in `_KEY_NAMES`, OVERRIDING inherited env) — so editing `.env` is enough; no `.mcp.json` change is needed to add a provider. Claude Code itself is the Claude perspective — **no Anthropic API calls are made**, by design.
- **Policy: strongest model + MAX thinking per leg** — the panel is only invoked for hard problems, so each leg is pinned to its best reasoning model and top effort tier. Reasoning is forced/model-encoded for some (Kimi) and a per-leg `reasoning_effort`/`thinking` dial for the rest, injected via `extra_body`. Economy is still reachable per call: pass `reasoning_effort="medium"/"low"/"off"`, and/or `providers="gemini,openai"` to fire a subset.

### public

- Single lazily-initialized `AsyncPublicApiClient` singleton, guarded by an `asyncio.Lock` (double-checked locking) — created on first tool call, never re-created.
- Tools are grouped in three tiers in the source: **Tier 1 Portfolio & Account** (`get_portfolio`, `get_balance`, `get_order_status`, `get_open_orders`, `get_fills`, `get_history`, `health_check`), **Tier 2 Market Data** (`get_quote`, `get_quotes`, `get_options_chain`, `get_option_greeks`, `get_expirations`, `list_instruments`), **Tier 3 Pre-Trade Analysis** (`preflight_order`, `preflight_credit_spread`, `preflight_debit_spread`).
- **Read-only by contract** — no order-execution tool exists; preflight tools estimate cost/fees/margin *without placing* an order. Place real orders through Sibyl's trading pipeline or the Public.com UI.

## Operative Env Vars / Knobs / Gotchas

**expert-panel** (`server.py`) — defaults to the strongest model + max thinking per leg; a leg is live only if its key is set:

| Leg | Key env var | Default model | Max-thinking sent |
|-----|-------------|---------------|-------------------|
| Gemini | `GEMINI_API_KEY` | `gemini-3.1-pro-preview` | `thinkingLevel=high` (the 3.x ceiling) |
| OpenAI | `OPENAI_API_KEY` | `gpt-5.5-pro` | `reasoning.effort=xhigh` (via `/v1/responses`) |
| Grok | `GROK_API_KEY` | `grok-4.5` | `reasoning_effort=high` |
| DeepSeek | `DEEPSEEK_API_KEY` | `deepseek-v4-pro` | `reasoning_effort=max` + thinking enabled |
| GLM (z.ai) | `ZAI_API_KEY` | `glm-5.2` | `reasoning_effort=max` + thinking enabled |
| Kimi (Moonshot) | `MOONSHOT_API_KEY` | `kimi-k3` | forced full thinking (no param) |
| Mistral (EU) | `MISTRAL_API_KEY` | `mistral-medium-2604` | `reasoning_effort=high` (its REASONING flagship; the medium tier IS the reasoning tier) |

| Shared const | Value | Effect |
|--------------|-------|--------|
| `DEFAULT_MAX_TOKENS` | `64000` | Output cap on every leg. Sized so MAX-thinking answers don't truncate (reasoning bills as output on most legs); the safe ceiling across all 7 (< Gemini's 65536 hard cap & DeepSeek's ~64K thinking cap). Billed per *actual* token, so the generous cap is free insurance. |
| `HTTP_TIMEOUT` | `600.0`s | Per external API call (max thinking on a hard problem can run tens of seconds). |
| `_KEY_NAMES` | tuple | The key-var names the repo-root `.env` bridge loads. Add a new provider's key name here so editing `.env` suffices. |

- Per-leg reasoning params are **gated to the model id** so an override model can't carry a param that would 400, and nothing leaks across the shared `/chat/completions` client. Grok gates on a verified-model tuple `_GROK_REASONING_MODELS = ("grok-4.3", "grok-4.5")`; Mistral gates on the tier prefix `"mistral-medium" in model` (not a pinned version — the medium tier IS the reasoning tier, so a version bump can't strand the gate); GLM on `"glm-5.2"`. A regression test (`test_default_models_pass_reasoning_gates`) asserts each current default still passes its gate — the tripwire for the "bumped the default, forgot the gate → silent LOW effort" bug (the #1431 class). OpenAI's mapper clamps `gpt-5.5-pro` to `{medium,high,xhigh}` (it rejects lower) to avoid a wasted 400.
- The five `/chat/completions` legs (Grok/DeepSeek/GLM/Kimi/Mistral) **stream** (`stream=True`, chunk-accumulated): long always-on-thinking generations used to die idle (blank ReadTimeouts, edge disconnects) — streamed reasoning deltas keep the wire hot (read timeout bounds only the gap *between* chunks; total wall capped). A mid-stream death after partial content returns the partial + a `[WARN]` tail; truncating `finish_reason`s (`length`/`content_filter`) and silent EOF are flagged. Rate-limit/error bodies render as `[ERROR] <label> (<model>) HTTP <code>: <msg>` — see `test_server.py`.
- Reasoning models surface their answer differently: DeepSeek/GLM/Kimi put the trace in a separate `reasoning_content` field (clean string `content`); Mistral packs typed blocks into `content`, so the shared client keeps the `type:"text"` blocks and drops the thinking trace.
- Unset key → `ask_<provider>` returns `"[ERROR] <KEY> not set"` and the leg is excluded from panel tools. With no configured legs, `panel_consult` / `panel_review` return `"[ERROR] No external models configured/selected. Set keys or widen \`providers\`."` — they never raise.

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
