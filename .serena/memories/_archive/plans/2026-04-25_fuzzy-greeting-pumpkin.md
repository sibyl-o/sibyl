# Plan: Sibyl Ops Console — Grafana + Slack ChatOps + Local-LLM NLQ

## Context

The current operator dashboard at `sibyl.oldham.io` is a FastAPI single-page app (`src/sibyl/monitoring/ops_dashboard.py`, ~2000 LOC + `static/dashboard.html` 682 LOC) fronted by Cloudflare Tunnel. The operator describes it as "kinda janky and shitty and really doesnt seem to do anything." Six audit agents (codebase + industry-research) confirm this in detail:

- **47 backend routes exist; only 12 are rendered.** `/api/architect/*`, `/api/risk-report`, `/api/portfolio-greeks`, `/api/strategies`, `/api/tournament`, `/api/execution-quality` all compute useful data and ship it nowhere.
- **No interactivity beyond `<a>` tags.** Polling-only (11 hardcoded `setInterval` loops, no exponential backoff, silent on 503/timeout — leaves stale data on screen indefinitely).
- **Kill switch is a bare green/red badge** with no history, no trip reason, no breaker details.
- **Quant-trader expectations missing**: PnL attribution by regime/strategy, latency p50/p95/p99 histograms, slippage decomposition (Lee-Ready/Huang-Stoll), model calibration/drift, adverse-selection rate, sector concentration heatmaps. The compute exists in `src/sibyl/monitoring/{pnl_attribution,transaction_cost,model_performance,adverse_selection}.py` but never reaches the screen.

Meanwhile **Grafana OSS 11.3 is already running** on `127.0.0.1:3000` (Tailscale-only) with Prometheus 30s scrape and exactly **6 panels in 1 dashboard** (`deploy/observability/grafana/dashboards/sibyl-overview.json`). 8 Prometheus metrics emitted from `src/sibyl/monitoring/metrics.py`. The infrastructure is provisioned but underused.

**Slack integration is one-way only.** `WebhookNotifier` (`src/sibyl/monitoring/webhooks.py`) supports 7 event types (kill_switch, large_trade, circuit_breaker, model_degradation, drawdown, risk_breach, system) via fire-and-forget HTTPS POST. 5 LLM batch jobs already wire alerts (SEC scout ≥70, daily commit review ≥70, overnight log review ≥70, Stan convergence failures, equities v8c soak floor breach). **No Slack incoming**: no bot token, no slash commands, no buttons, no socket mode. The recommendation pipeline (`8bd658fe`: rec → operator confirm → fill) is CLI-driven; operator copies request_id from Slack to terminal.

**Local Ollama 70B (llama3.3:70b-instruct-q4_K_M)** is loaded and idle most of the day. RAG index over research_registry + commits + audit_trail was shipped this session (`src/sibyl/research/rag_index.py`).

**Intended outcome**: retire the FastAPI dashboard's *visual surface*, consolidate all visibility on Grafana with task-specific dashboards (Live/Risk/Per-domain/Infra), upgrade Slack to a real Slack app with slash commands + interactive buttons, and add a narrow NLQ tool (`/sibyl ask`) that uses Ollama tool-calling to translate plain English into PromQL + RAG queries with cited results.

The FastAPI app stays — but **demoted to a data-and-action API** (Slack endpoint receiver, JSONL→Grafana Infinity datasource, Prometheus metrics emitter, action gateway). HTML/JS surface is removed.

## Architecture decisions (defaults; operator can override)

1. **Slack endpoint exposure: Socket Mode**, not Cloudflare Tunnel. The GMK is Tailscale-only and `slack_bolt` Socket Mode opens an outbound WebSocket to Slack, eliminating any public URL. No HMAC inbound verification needed. Cost: requires `SLACK_APP_TOKEN` (xapp-) + `SLACK_BOT_TOKEN` in `/etc/sibyl/env`. (If operator prefers public ingress for any reason, switch to Tailscale Funnel + signature verification — `slack_bolt` supports both with one parameter swap.)

2. **Keep `ops_dashboard.py` as the data + action API**. Strip the HTML/JS surface (`static/dashboard.html` and the routes that serve it: `GET /`, the SSE stream). Keep all `/api/*` endpoints — they're useful for Grafana's Infinity datasource (file-based JSONL → table panels) and for the Slack `/sibyl status` command. Add new `/slack/events` and `/slack/commands` routes via `slack_bolt`'s `AsyncSlackRequestHandler`. RBAC stays.

3. **Grafana-as-code via JSON in git** (not Grafana Git Sync — that's Grafana Cloud only). Provisioning already scaffolded at `deploy/observability/grafana/provisioning/dashboards/`; new dashboards land as JSON in `deploy/observability/grafana/dashboards/` and Grafana auto-reloads. PR-gated changes; kill the "janky over time" rot pattern.

4. **Slack channels: 3-tier severity routing.** `#sibyl-pages` (critical, @-mentions, ack-required), `#sibyl-ops` (warnings, silent), `#sibyl-digest` (daily 08:00 UTC summary, info-only). Replaces today's single firehose. Existing `WebhookNotifier` callers route by event severity → channel.

5. **LLM scope: Ring 1 + Ring 2 only this round.**
   - **Ring 1**: `/sibyl ask` — Ollama tool-calling over a 4-tool surface (prom_query, rag_search, audit_trail_window, list_active_strategies). Read-only. Always cites tool calls + Grafana deep-link. Skip the freeform chatbot pattern.
   - **Ring 2**: morning digest — already 80% built (Agent O's uncommitted `scripts/operator_brief.py`). Re-purpose its aggregator to post directly to `#sibyl-digest` with Block Kit formatting.
   - **Skip Ring 3** (investigative agent with mutations) — not worth the safety scaffolding for a single-operator system.

6. **Skip Loki for now**. Single-host scale + ~30 metrics + JSONL outputs don't justify the ~300 MB-1.5 GB memory floor and label-hygiene overhead. Revisit when we want metric→log pivot in the same UI. Use `journalctl -u sibyl-*` + `sudo journalctl -p err` for log triage; LLM `/sibyl ask` can shell out to journalctl as a tool if needed later.

## Target architecture

```
┌─────────────────────────────────────────────────────────────────┐
│  Slack (workspace: oldham)                                      │
│  ├── #sibyl-pages    (critical, @mentions, ack required)        │
│  ├── #sibyl-ops      (warnings, silent)                         │
│  └── #sibyl-digest   (08:00 UTC daily, info-only)               │
└──────────┬──────────────────────────────┬──────────────────────┘
           │ Socket Mode (outbound WS)    │ webhook (one-way alerts)
           ▼                              ▲
┌──────────────────────────────────────────┴──────────────────────┐
│  GMK (Tailscale-only)                                            │
│  ┌────────────────────────────────────────────────────────────┐ │
│  │  ops_dashboard.py (FastAPI) — DATA + ACTION API            │ │
│  │  ├── existing /api/* (47 routes; HTML surface removed)     │ │
│  │  ├── NEW /slack/{events,commands} via slack_bolt           │ │
│  │  ├── NEW /actions/{halt,approve,resume} (audit-logged)     │ │
│  │  └── /metrics (Prometheus exposition)                      │ │
│  └────────────────────────────────────────────────────────────┘ │
│  ┌────────────────────────────────────────────────────────────┐ │
│  │  Prometheus (existing) + Loki (skip)                       │ │
│  │  Scrapes :8271/metrics every 30s; retention 30d            │ │
│  └────────────────────────────────────────────────────────────┘ │
│  ┌────────────────────────────────────────────────────────────┐ │
│  │  Grafana (existing) — 4 dashboards (provisioned via JSON)  │ │
│  │  ├── sibyl-live.json       entry point, ~12 panels         │ │
│  │  ├── sibyl-risk.json       drawdown, calibration, slippage │ │
│  │  ├── sibyl-domain.json     templated by $domain variable   │ │
│  │  └── sibyl-infra.json      USE method on NucBox            │ │
│  │  Datasources: Prometheus, Infinity (JSONL via /api/*)      │ │
│  └────────────────────────────────────────────────────────────┘ │
│  ┌────────────────────────────────────────────────────────────┐ │
│  │  Ollama (existing) — llama3.3:70b for /sibyl ask + digest  │ │
│  │  Tool-calling: prom_query / rag_search / audit / strategies│ │
│  └────────────────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────────────────┘
```

## Implementation phases

### Phase A — Strip HTML surface + new Prometheus metrics (1 session)

- **Strip HTML from `ops_dashboard.py`**: remove `GET /`, the `static/` mount, the SSE stream that only serves the kill-switch widget. Keep `/api/*` and `/metrics`. ~50 LOC delete.
- **Expand `metrics.py`** from 8 gauges to ~25, drawn from the agents' top-20 inventory:
  - `sibyl_realized_pnl_usd_total{strategy}` (counter, replaces existing cents gauge)
  - `sibyl_drawdown_pct{strategy}`, `sibyl_drawdown_usd{strategy}` (gauge)
  - `sibyl_sortino_30d{strategy}` (gauge, computed nightly)
  - `sibyl_open_positions_count{domain}` (gauge)
  - `sibyl_gross_exposure_usd{domain}` (gauge)
  - `sibyl_fill_latency_seconds_bucket` (histogram with le buckets 10ms / 50ms / 100ms / 500ms / 1s / 5s / 10s)
  - `sibyl_slippage_bps{strategy,decomp="adverse_selection|impact|opportunity"}` (gauge)
  - `sibyl_model_calibration_psi{model}` (gauge)
  - `sibyl_regime_state{domain}` (gauge with state mapping 0/1/2/3 = unknown/low_vol/high_vol/crisis)
  - `sibyl_timer_last_run_status{unit}` (gauge 0/1)
  - `sibyl_recommendation_queue_depth{strategy}` (gauge)
  - `sibyl_audit_trail_event_total{event_type}` (counter — kill_switch / order_fill / operator_override etc.)
- **No new infra**. Existing Grafana auto-reloads dashboards from `deploy/observability/grafana/dashboards/`.

### Phase B — Four Grafana dashboards as JSON (1-2 sessions)

Land as files under `deploy/observability/grafana/dashboards/` so Grafana auto-provisions them.

**`sibyl-live.json`** (entry-point, refresh 10s, range 6h, ~12 panels):
- Top stats row (h=4): NAV $ · Day PnL $ · Gross expo % · Open recs count — `colorMode: "background"`
- Regime row (h=4): state-timeline panel per domain (7 strips)
- PnL (h=8): cumulative realized PnL stacked-area by strategy + Grafana annotations layer for kill-switch trips
- Exposure (h=8): bar gauge of position concentration vs limit (sorted desc, LCD display mode)
- Latency (h=8): heatmap of `sibyl_fill_latency_seconds_bucket` with p50/p95/p99 lines overlaid
- Queue (h=6): table from `/api/recommendations/pending` via Infinity datasource
- Heartbeat (h=4): stat panel grid `sibyl_heartbeat_age_seconds{domain}` with thresholds
- Timer status (h=6): table of last 24h timer runs (success/failed/skipped) — Infinity from `/api/timers`

**`sibyl-risk.json`** (range 30d, ~10 panels):
- Equity curve (timeseries, log/linear toggle)
- Drawdown timeseries (area below 0)
- Rolling 30d Sortino (timeseries)
- Calibration plot (heatmap predicted-prob × realized-prob × count)
- Slippage decomposition (timeseries 3-series stacked: adverse_selection / impact / opportunity)
- PnL attribution by regime (table from `/api/pnl-attribution`)
- Reconciliation drift (timeseries with annotation on every reconciliation run)
- VaR-95 / ES-95 (stat panels from nightly `risk_nightly.py` parquet via Infinity)

**`sibyl-domain.json`** (templated by `$domain` Grafana variable, ~10 panels):
- Per-domain PnL, positions, fills, heartbeat, model performance, recent debate-league verdicts.
- Replaces the need for 7 hand-written per-domain dashboards.

**`sibyl-infra.json`** (range 1h, ~8 panels):
- USE method on NucBox: CPU util / mem / disk / network — node_exporter
- Sibyl service uptime (RED method): per-service request rate / error rate / duration p95
- Ollama: tokens/s, GPU mem, queue depth (https://github.com/NorskHelsenett/ollama-metrics if we install it; else parse `ollama ps`)
- Borg backup last status + size (gauge from JSONL)
- Tailscale state (binary)

**Grafana annotations API** is used for kill-switch trips (cross-cutting overlay on Live + Risk):
```bash
curl -X POST $GRAFANA/api/annotations \
  -H "Authorization: Bearer $TOK" \
  -d '{"time":<ms>,"timeEnd":<ms>,"tags":["kill_switch","strategy:momo_v3"],
       "text":"Kill switch tripped: drawdown -3.2% breached -3% limit"}'
```
Wire this into `strategy_kill_switch.py` so every trip auto-annotates.

### Phase C — Slack app (Socket Mode + slash commands + interactive buttons) (1-2 sessions)

**Slack app manifest** (paste into https://api.slack.com/apps → Create from manifest):
```yaml
display_information:
  name: Sibyl Ops
  description: Trading operator console
  background_color: "#0b1b2b"
features:
  bot_user:
    display_name: sibyl
    always_online: true
  slash_commands:
    - command: /sibyl
      description: Sibyl trading control
      usage_hint: "status | halt <strategy> | approve <rec_id> | dashboard <name> | ask <question>"
oauth_config:
  scopes:
    bot: [commands, chat:write, chat:write.public, links:write]
settings:
  interactivity: { is_enabled: true }
  socket_mode_enabled: true
```

**Implementation in `ops_dashboard.py`** using `slack_bolt`:
- Add `slack_bolt[async]` to `pyproject.toml` optional `[ops]` extra (mirror existing optional pattern from CLAUDE.md).
- New `src/sibyl/monitoring/slack_app.py` — `AsyncApp` instance, slash command handler dispatching to:
  - `/sibyl status` → Block Kit message with NAV / day PnL / gross expo / open recs + button to "Open Live Ops dashboard" (deep-link to Grafana `sibyl-live` with current time range)
  - `/sibyl halt <strategy>` → confirmation modal (Block Kit dialog) → on confirm, calls existing `kill_switch.trip(strategy, reason="manual via slack", actor=user_id)` and posts publicly to `#sibyl-ops` for audit
  - `/sibyl approve <rec_id>` / `/sibyl reject <rec_id>` → calls `recommendations.resolve(rec_id, decision, actor)` and edits the original recommendation message in place via `chat.update`
  - `/sibyl dashboard <name>` → Slack-unfurled link to Grafana with `var-strategy` / `from`/`to` pre-filled
  - `/sibyl ask <question>` → posts "thinking..." then offloads to background task (see Phase D)
- Block-action handlers for `rec_approve` / `rec_reject` buttons on alert messages — same code paths as slash commands.

**Audit-log every action**: every Slack-triggered mutation writes to `data/audit_trail.jsonl` with `{event_type: operator_override, actor: <slack_user_id>, action: halt|approve|reject, target: <strategy_or_rec_id>, source: slack, ts: ...}`.

**Channel routing**: extend `WebhookNotifier` config to map event severity → channel:
```toml
# /etc/sibyl/env additions
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
SLACK_SIGNING_SECRET=...
SLACK_CHANNEL_PAGES=C0123ABCD     # #sibyl-pages
SLACK_CHANNEL_OPS=C0234EFGH       # #sibyl-ops
SLACK_CHANNEL_DIGEST=C0345IJKL    # #sibyl-digest
```
`WebhookNotifier.notify()` gains a `severity` arg; routes to the right channel. Critical events @-mention the operator.

**New systemd unit**: `deploy/systemd/sibyl-slack-app.service` — persistent, `Restart=on-failure`, `User=sibyl`, runs `uv run python -m sibyl.monitoring.slack_app`.

### Phase D — `/sibyl ask` (Ollama tool-calling NLQ) (1 session)

**Concept**: 70B is the *router*, not the analyst. Operator types `/sibyl ask "why is crypto pnl down today?"`. Bolt acks within 3s, posts "thinking..." to channel, offloads to background task.

**Tool surface** (4 tools, all read-only):
```python
tools = [
  {"name": "prom_query", "description": "Run instant or range PromQL query against sibyl_* namespace.",
   "parameters": {"expr": str, "range_minutes": int}},
  {"name": "rag_search", "description": "Semantic search over research_registry + commits + audit_trail.",
   "parameters": {"query": str, "k": int}},
  {"name": "audit_trail_window", "description": "audit_trail rows in time window, optionally by event_type.",
   "parameters": {"start": str, "end": str, "event_type": str}},
  {"name": "list_active_strategies", "description": "Current strategies + armed status + day PnL.",
   "parameters": {}},
]
```

**Implementation**: `src/sibyl/monitoring/llm_nlq.py`:
- `answer(question: str) -> Answer` — calls `httpx.post("http://localhost:11434/api/chat", json={"model":"llama3.1:70b","messages":...,"tools":tools,"stream":False})`.
- Tool dispatcher executes the model's tool calls, feeds results back to model, loops until model answers or hits 3-tool-call cap.
- Returns `Answer(text, citations, grafana_link)` where citations include the tool calls + their queries.
- Bolt handler edits the "thinking..." message via `response_url` with the final answer in Block Kit.

**Guardrails**:
- PromQL whitelist: parse via `prometheus-api-client` library AST, reject anything that isn't `sibyl_*` namespace or is a label-mutating function.
- Cost cap: max 3 tool calls per question, 5s per call timeout.
- Always include a link `/d/explore?expr=...&from=...&to=...` so operator can click into Grafana and verify.
- Trace it: emit `sibyl_llm_tool_calls_total{tool=...}` counter and `sibyl_llm_response_seconds` histogram so the assistant is self-monitoring.
- Use `model="claude-sonnet-4-5-20250929"` (translates to 70B via `local_client.resolve_model()`) — quality matters here, not speed.

**Tests**: `tests/unit/monitoring/test_llm_nlq.py` — fake LLM client, scripted tool responses, verify dispatcher loop terminates, verify PromQL whitelist rejects malicious queries.

### Phase E — Morning digest (integrate Agent O's work) (half session)

Agent O (round-5, in worktree `worktree-agent-ae08f4a590076a94a`) already built `scripts/operator_brief.py` aggregating 11 sources into a Markdown digest. Status: 25 tests pass, uncommitted (plan mode hit before commit).

To do:
- Commit + merge that branch to main (post-plan-mode).
- Adapt the output to Block Kit (instead of plain markdown) for `#sibyl-digest`.
- Wire systemd unit to use `SLACK_CHANNEL_DIGEST` for delivery.
- Add an LLM "headline" hook: after building the structured digest, feed to 70B with prompt "summarize the operator's overnight in 6 bullets, flag anything that needs human attention. Cite the source for each bullet." Append to top of digest message.

Already-built systemd timer fires daily 12:00 UTC; for digest we want `Sat *-*-* 08:00:00 America/New_York` (US trading-day start). Update `OnCalendar=` accordingly.

## Critical files (modified or created)

**Modified:**
- `src/sibyl/monitoring/ops_dashboard.py` — strip HTML surface (~50 LOC delete), add Slack route handlers (~30 LOC add)
- `src/sibyl/monitoring/metrics.py` — expand from 8 to ~25 metrics
- `src/sibyl/monitoring/webhooks.py` — add severity → channel routing
- `src/sibyl/monitoring/strategy_kill_switch.py` — emit Grafana annotation on every trip
- `pyproject.toml` — add `slack_bolt[async]`, `prometheus-api-client` to optional `[ops]` extra
- `/etc/sibyl/env` (on GMK) — add Slack tokens + channel IDs
- `scripts/operator_brief.py` (in Agent O's branch) — adapt output to Block Kit, retarget to `#sibyl-digest`
- `deploy/systemd/sibyl-operator-brief.timer` — adjust to `Sat *-*-* 08:00:00 EST` if not already

**New:**
- `src/sibyl/monitoring/slack_app.py` — `slack_bolt` AsyncApp, command + action handlers
- `src/sibyl/monitoring/llm_nlq.py` — Ollama tool-calling NLQ for `/sibyl ask`
- `src/sibyl/monitoring/llm_tools.py` — the 4 tool implementations (prom_query / rag_search / audit / strategies)
- `deploy/systemd/sibyl-slack-app.service` — persistent Slack Socket Mode listener
- `deploy/observability/grafana/dashboards/sibyl-live.json` (~12 panels)
- `deploy/observability/grafana/dashboards/sibyl-risk.json` (~10 panels)
- `deploy/observability/grafana/dashboards/sibyl-domain.json` (templated, ~10 panels)
- `deploy/observability/grafana/dashboards/sibyl-infra.json` (~8 panels)
- `tests/unit/monitoring/test_slack_app.py` — slash commands + action handlers (mocked Bolt context)
- `tests/unit/monitoring/test_llm_nlq.py` — tool dispatcher loop + PromQL whitelist
- `tests/unit/monitoring/test_metrics_expanded.py` — verify all 25 new metrics emit
- `docs/runbooks/slack_app_first_run.md` — Slack manifest install, token rotation, channel setup

**Deleted (post-Phase-A, after Grafana coverage confirmed):**
- `src/sibyl/monitoring/static/dashboard.html` (682 LOC)
- The `/` and `GET /api/stream` HTML/SSE routes in `ops_dashboard.py`

## Rollout sequence (single PR per phase, soak between)

1. **Phase A — metrics expansion + HTML strip** → deploy, verify Grafana panels still render (since old dashboard reads existing 8 metrics, expansion is additive). Soak 1 day.
2. **Phase B — 4 new Grafana dashboards** → land JSON files in `deploy/observability/grafana/dashboards/`, Grafana auto-provisions, verify each dashboard renders with real data. Soak 2 days.
3. **Phase C — Slack app** → deploy, manually test each slash command + button. Verify halt/approve/reject paths write to `audit_trail.jsonl`. Soak 1 day.
4. **Phase D — `/sibyl ask`** → deploy, manually test 5-10 queries against the running system. Soak 2 days.
5. **Phase E — morning digest** → wire to `#sibyl-digest`, verify first delivery on next trading day.

Total: **5-7 sessions, ~2-3 weeks at normal cadence**, with 1-2 day soak between phases.

## Verification

- **Phase A**: `curl http://localhost:8271/metrics | grep sibyl_` shows 25+ metrics. Existing `sibyl-overview.json` Grafana dashboard still renders.
- **Phase B**: Open each of `/d/sibyl-live`, `/d/sibyl-risk`, `/d/sibyl-domain?var-domain=crypto`, `/d/sibyl-infra` — every panel shows data, no "No data" red borders.
- **Phase C**: `/sibyl status` returns within 3s with current state. `/sibyl halt momo_v3` → confirmation modal → on confirm, kill_switch trips and posts to `#sibyl-ops`. Approve/reject buttons on a sample recommendation message work end-to-end and log to audit trail.
- **Phase D**: `/sibyl ask "what's the biggest drawdown today?"` returns within 30s with a cited PromQL query and a Grafana deep-link. PromQL whitelist test: `/sibyl ask "drop_label_replace(...)"` is rejected.
- **Phase E**: First Saturday morning after deployment, a 6-bullet digest lands in `#sibyl-digest` between 08:00–08:05 EST.

## Open operator decisions (3, low-stakes)

These don't change the plan structurally; flagging so operator can override before implementation:

1. **Slack workspace**: which Slack workspace + are the 3 channels created? If using existing workspace, operator creates `#sibyl-pages`, `#sibyl-ops`, `#sibyl-digest` and grants the bot user access.
2. **Operator Slack user ID** (for `@`-mentions on critical alerts) — operator provides their `U0...` ID.
3. **Cloudflare tunnel for sibyl.oldham.io**: keep up (in case we want a public read-only status page later) or kill? My default: kill it after Phase A. The Tailscale-only Grafana is the new dashboard; nothing should be public.

## Don't touch

- The 47 existing `/api/*` routes (Grafana Infinity needs them; `/sibyl status` uses them)
- Existing Prometheus metric names (only adding, never renaming — preserves the existing `sibyl-overview.json` dashboard)
- `WebhookNotifier`'s 7 event types (only adding severity routing on top)
- The recommendation pipeline's CLI fallback (`sibyl rec approve`) — Slack is additive, not replacing
- Round 4-5 timers + their JSONL outputs — they all become Grafana data sources via Infinity, not deleted
- Agent O's work on `scripts/operator_brief.py` — integrated in Phase E

## Known unknowns

- **Slack rate limits** on the morning digest (3 messages/sec for chat.postMessage). 6 bullets shouldn't trip it but verify with test post.
- **Ollama tool-calling reliability on `llama3.3:70b`** — Honeycomb's NLQ paper reports 94% success with GPT-3.5; local 70B may need prompt iteration. Track via the `sibyl_llm_response_seconds` histogram + a thumbs-up/down button on each `/sibyl ask` response (logged for prompt tuning).
- **Grafana provisioning quirks**: dashboards-as-JSON sometimes fight UI edits. Document "edit in UI → export JSON → commit" workflow in the runbook.

## Research artifacts (saved for reference)

Two deep-research outputs were generated this session but plan mode prevented saving them. After plan exit, save to:
- `docs/research/ops_dashboard_redesign_research.md` — industry references (Citadel/Jane Street/Two Sigma/Datadog/Honeycomb), 20-metric inventory, Slack ops patterns, anti-patterns, ChatOps angle
- `docs/research/grafana_slack_ops_design.md` — concrete Grafana panel JSON, PromQL examples, Slack manifest YAML, FastAPI route stubs, Ollama tool-calling architecture
