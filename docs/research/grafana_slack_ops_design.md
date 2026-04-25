# Grafana Dashboard Design + Slack Interactive Ops — Implementation Reference

Practical reference doc for the Grafana + Slack + Ollama-NLQ build planned in `~/.claude/plans/fuzzy-greeting-pumpkin.md`. Source: deep-researcher agent session 2026-04-25.

## 1. Grafana panel design patterns for trading

Grafana 11 ships ~25 visualizations. For a trading control room you need 7. Pick by the question the panel answers, not by what looks pretty.

### 1a. Time series — "how is X evolving?"
Default for any rate / level / cumulative quantity.
- **stepBefore** for fill/trade events (discrete), **linear** for mark-to-market series
- **stack=normal** + **fillOpacity=20** for PnL-by-strategy stacked area
- Field overrides for second Y-axis (PnL $ vs return %)

PromQL — realized PnL by strategy, cumulative since UTC midnight:
```promql
sum by (strategy) (
  sibyl_realized_pnl_usd_total
  - sibyl_realized_pnl_usd_total @ start()
)
```

### 1b. Stat — "the single number that matters right now"
Win rate, intraday Sharpe, gross exposure, kill-switch armed/disarmed.
- `colorMode: "background"` — entire tile turns red when bad
- `graphMode: "area"` for embedded sparkline
- `text.titleSize / valueSize` for wall display

```promql
sum(increase(sibyl_trades_won_total[1d]))
  / sum(increase(sibyl_trades_closed_total[1d]))
```

### 1c. Gauge / Bar gauge — "how close to a hard limit?"
Position concentration as % of NAV vs policy ceiling, VaR utilization, margin used.
```promql
max by (book) (
  sibyl_position_notional_usd
  / on() group_left() sibyl_account_nav_usd
)
```
Thresholds: 0–0.4 green, 0.4–0.7 amber, 0.7–1 red.

### 1d. Heatmap — "what is the distribution doing?"

**Fill-latency from histogram:**
```promql
sum by (le) (rate(sibyl_fill_latency_seconds_bucket[5m]))
```
Format=`Heatmap`, Y-axis from buckets. Overlay p95:
```promql
histogram_quantile(0.95, sum by (le) (rate(sibyl_fill_latency_seconds_bucket[5m])))
```

### 1e. State timeline — "what regime are we in?"
Discrete categorical bands per domain. Use `Value mappings` to color states.
```promql
sibyl_regime_state{domain=~"$domain"}
```

### 1f. Annotation timeline — "when did things break?"
Don't build kill-switch trip history as a panel. Push events into Grafana's annotations API and let them show as vertical lines on every PnL/exposure panel:
```bash
curl -X POST $GRAFANA/api/annotations \
  -H "Authorization: Bearer $TOK" -H "Content-Type: application/json" \
  -d '{"time":1714000000000,"timeEnd":1714000600000,
       "tags":["kill_switch","strategy:momo_v3"],
       "text":"Kill switch tripped: drawdown -3.2% breached limit -3%"}'
```
Filter the annotation query in each panel by tag.

### 1g. Table — "the queue / the ledger"
Pending recommendations, last 50 fills, current open positions. **Cell display mode = color background** for PnL columns. JSONL inputs from systemd timers via Grafana's **Infinity** plugin (or our existing read-only FastAPI endpoints).

## 2. Loki / Promtail decision

**Recommendation: skip Loki for now.** Single-host scale + ~30 metrics + JSONL outputs don't justify the ~300 MB-1.5 GB memory floor. Promtail is feature-frozen anyway; new work goes to **Grafana Alloy**.

Use `journalctl -u sibyl-* -S '1h ago' | rg ...` for log triage. Revisit when we want metric→log pivot in the same UI.

## 3. Grafana alert routing → Slack

**Important:** Grafana's built-in Slack contact point only customizes title and body text. Cannot emit native Block Kit blocks from Grafana itself. Two routes:

1. **Grafana → Slack contact point (text only)** — fine for low-stakes alerts
2. **Grafana → Webhook contact point → FastAPI → Slack `chat.postMessage` with blocks** — what you want for actionable alerts

### 3a. Plain Slack contact-point provisioning
```yaml
# /etc/grafana/provisioning/alerting/contact-points.yaml
apiVersion: 1
contactPoints:
  - orgId: 1
    name: slack-ops
    receivers:
      - uid: slack-ops-1
        type: slack
        settings:
          url: https://hooks.slack.com/services/T.../B.../...
          title: '{{ template "sibyl.title" . }}'
          text:  '{{ template "sibyl.body"  . }}'
```

### 3b. Notification template
```gotemplate
{{ define "sibyl.title" -}}
[{{ .Status | toUpper }}] {{ .CommonLabels.alertname }} ({{ .CommonLabels.severity }})
{{- end }}

{{ define "sibyl.body" -}}
{{ range .Alerts -}}
*Strategy:* `{{ .Labels.strategy }}`  *Value:* {{ .Annotations.value }}
*Started:* {{ .StartsAt.Format "15:04:05 MST" }}
*Runbook:* {{ .Annotations.runbook }}
{{ end -}}
{{- end }}
```

## 4. Slack interactive ops — concrete implementation

### 4a. Library: `slack_bolt` for Python
Already ships HMAC verification, FastAPI handler, decorators for slash commands and actions. Avoid raw webhook-only.

### 4b. Slack app manifest (paste into https://api.slack.com/apps)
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
  socket_mode_enabled: true   # outbound WS, no public URL needed
```

### 4c. FastAPI route stubs
```python
import os, re, asyncio
from slack_bolt.async_app import AsyncApp
from slack_bolt.adapter.fastapi.async_handler import AsyncSlackRequestHandler

bolt = AsyncApp(
    token=os.environ["SLACK_BOT_TOKEN"],
    signing_secret=os.environ["SLACK_SIGNING_SECRET"],
)
handler = AsyncSlackRequestHandler(bolt)
GRAFANA = "https://grafana.tail-XXXX.ts.net"

@bolt.command("/sibyl")
async def sibyl_cmd(ack, command, respond):
    await ack()                       # MUST ack within 3 s
    text = (command["text"] or "").strip()
    sub, _, rest = text.partition(" ")
    if sub == "status":
        await respond(blocks=await render_status())
    elif sub == "halt":
        await respond(await halt_strategy(rest, command["user_id"]))
    elif sub == "approve":
        await respond(await approve_rec(rest, command["user_id"]))
    elif sub == "dashboard":
        slug = re.sub(r"[^a-z0-9-]", "", rest.lower())
        await respond(f"<{GRAFANA}/d/{slug}|Open {slug}>")
    elif sub == "ask":
        asyncio.create_task(answer_async(rest, command["response_url"]))
        await respond("thinking...")
    else:
        await respond("usage: status | halt <s> | approve <id> | dashboard <name> | ask <q>")

@bolt.action(re.compile(r"^rec_(approve|reject)$"))
async def rec_decision(ack, body, action, respond):
    await ack()
    rec_id = action["value"]
    decision = action["action_id"].split("_")[1]
    user = body["user"]["id"]
    # ... call into Sibyl core ...
    await respond(text=f":white_check_mark: {decision} on `{rec_id}` by <@{user}>",
                  replace_original=True)
```

### 4d. Approve/Reject button blocks
```python
def rec_blocks(rec):
    return [
      {"type":"section","text":{"type":"mrkdwn",
        "text": f"*Recommendation* `{rec['id']}`\n"
                f"*Strategy:* {rec['strategy']}  *Edge:* {rec['edge_bps']} bps\n"
                f"*Size:* ${rec['notional']:,.0f}"}},
      {"type":"actions","block_id":"rec_actions","elements":[
        {"type":"button","style":"primary","action_id":"rec_approve",
         "text":{"type":"plain_text","text":"Approve"},"value":rec["id"]},
        {"type":"button","style":"danger","action_id":"rec_reject",
         "text":{"type":"plain_text","text":"Reject"},"value":rec["id"]},
        {"type":"button","action_id":"rec_open",
         "text":{"type":"plain_text","text":"Dashboard"},
         "url": f"{GRAFANA}/d/strategy-attribution?var-strategy={rec['strategy']}"}]}]
```

## 5. `/sibyl ask` — Ollama tool-calling architecture

70B is the **router**, not the analyst. Function-calling (tool use) over a small set of hand-written tools, with RAG only as fallback.

```
User question (Slack)
        ↓
   /slack/commands (slack_bolt acks fast)
        ↓
   Ollama 70B  (chat with tools=[...])
        ↓ model emits one of:
        │   • prom_query(promql, range)
        │   • rag_search(query, k)
        │   • read_audit(start, end, kind)
        │   • list_active_strategies()
        ↓
   Tool dispatcher (your code)
        │   ── Prometheus HTTP API
        │   ── Sibyl RAG index
        │   ── audit_trail JSONL
        ↓
   Tool result → fed back to model → final reply with cited tool calls
```

Why tool-calling beats pure RAG:
1. High-value questions are quantitative ("realized PnL on momo_v3 yesterday?") — RAG can't answer that, only Prometheus
2. RAG answers the causal narrative; you want both, dispatched by the model
3. Tool calls are auditable — log `(question, tool_call, result, final_answer)`

```python
tools = [
  {"type":"function","function":{"name":"prom_query",
    "description":"Run instant or range PromQL query.",
    "parameters":{"type":"object","properties":{
      "expr":{"type":"string"},"range_minutes":{"type":"integer","default":0}},
      "required":["expr"]}}},
  {"type":"function","function":{"name":"rag_search",
    "description":"Semantic search over research_registry, commits, audit_trail.",
    "parameters":{"type":"object","properties":{
      "query":{"type":"string"},"k":{"type":"integer","default":5}}}}},
  {"type":"function","function":{"name":"audit_trail_window",
    "description":"audit_trail rows in time window, optionally by event_type.",
    "parameters":{"type":"object","properties":{
      "start":{"type":"string"},"end":{"type":"string"},"event_type":{"type":"string"}}}}},
  {"type":"function","function":{"name":"list_active_strategies",
    "description":"Current strategies + armed status + day PnL.",
    "parameters":{"type":"object","properties":{}}}},
]
```

**Guardrails day 1:**
- Whitelist PromQL — parse and reject anything not in `sibyl_*` namespace or that mutates labels
- Cost cap: max 3 tool calls per question, 5s per call
- Always include the PromQL the model ran + a Grafana `/d/explore` link
- Trace it: `sibyl_llm_tool_calls_total{tool}` counter + `sibyl_llm_response_seconds` histogram

## 6. 4 dashboard layouts

### 6a. Live Trading Ops (refresh 10s, range 6h)
| Row | Panels |
|---|---|
| Top stats (h=4) | NAV · Day PnL · Gross expo · Open recs — stat with background color |
| Regime (h=4) | State timeline per domain |
| PnL (h=8) | Cumulative realized PnL stacked-area + kill-switch annotations |
| Exposure (h=8) | Bar gauge: position concentration vs limit (LCD mode) |
| Latency (h=8) | Heatmap of fill latency + p50/p95/p99 lines |
| Queue (h=6) | Table: pending recs (Infinity from JSONL) |

### 6b. Strategy Attribution (templated $strategy, range 30d)
- Equity curve (log/linear toggle)
- Drawdown timeseries (area below 0)
- Rolling 20d Sharpe
- Win rate / avg-R / profit factor (3 stat panels)
- Hit-rate by hour-of-day (heatmap)
- Trade ledger (table from JSONL)
- Slippage vs size scatter (XY chart)

### 6c. Model Health
- Debate-league win rates per agent (timeseries)
- Calibration plot — predicted-edge vs realized-edge buckets (heatmap)
- RAG index size, embed latency p95
- Ollama: tokens/s, GPU mem, queue depth
- `/sibyl ask` quality: tool-call counter, response-time histogram, thumbs-up rate

### 6d. Incident Review (range = incident window, no live refresh)
- All annotations table (filtered by tag)
- Side-by-side timeseries: PnL, regime state, fill latency, queue depth — synced cursor
- Audit-trail log table (Loki query if enabled, else FastAPI bridge)
- Recommendation decisions table (approve/reject + by-whom)
- "Replay" link that pops time range into Live Ops

Promote saved-search variables across all dashboards: `$strategy`, `$severity`. Use Grafana variable inheritance so navigating preserves context.

## Sources

- [Grafana visualizations](https://grafana.com/docs/grafana/latest/panels-visualizations/visualizations/)
- [Grafana annotations API](https://grafana.com/docs/grafana/latest/developers/http_api/annotations/)
- [Grafana Slack contact point](https://grafana.com/docs/grafana/latest/alerting/configure-notifications/manage-contact-points/integrations/configure-slack/)
- [Loki deployment modes](https://grafana.com/docs/loki/latest/get-started/deployment-modes/)
- [Slack Bolt for Python](https://github.com/slackapi/bolt-python)
- [Bolt FastAPI example](https://github.com/slackapi/bolt-python/blob/main/examples/fastapi/app.py)
- [Slack Block Kit](https://api.slack.com/block-kit)
- [Slack manifest reference](https://docs.slack.dev/reference/app-manifest/)
- [Verifying requests from Slack](https://docs.slack.dev/authentication/verifying-requests-from-slack/)
- [Ollama tool calling](https://docs.ollama.com/capabilities/tool-calling)
- [ollama-metrics exporter](https://github.com/NorskHelsenett/ollama-metrics)
- [Honeycomb Query Assistant](https://www.honeycomb.io/blog/introducing-query-assistant)

(Full source list in conversation transcript / agent report at session 2026-04-25.)
