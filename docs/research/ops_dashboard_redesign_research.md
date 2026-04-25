# Ops Dashboard Redesign — Industry Research

Research session 2026-04-25. Operator running indie quant (Sibyl), 7 trading domains, GMK NucBox, Tailscale-only. Already has Prom + Grafana + Slack webhooks + local 70B Llama. Goal: retire `sibyl.oldham.io` FastAPI page, consolidate on Grafana, level up Slack.

## Reference systems (5)

1. **Citadel Securities** — public engineering material confirms Prom+Grafana stack at the highest end. Differentiator is what's on screen + what's automated, not the tool.
2. **Jane Street** — observability is a first-class engineering discipline (e.g., `magic-trace`, `memtrace`); their risk system is a *separate enforcement layer* from dashboards. Takeaway: don't conflate dashboards with kill switches.
3. **Two Sigma** — Reliability Engineer (Trading) role explicitly covers observability / operability / scalability / availability as four distinct things. Takeaway: budget separate dashboards for the four concerns.
4. **Datadog Bits AI / Bits AI SRE** — agentic ops exposed in web, mobile, and Slack. Takeaway: expose the AI assistant where the human already is (the alert thread), don't bolt a chatbot onto Slack.
5. **Honeycomb Query Assistant** — narrow NLQ translator, ~94% success rate. Takeaway: for our 70B Llama, mirror this — narrow tool that turns plain English into PromQL/MetricQL, not a freeform chatbot.

## Top-20 metrics inventory (ranked S-tier first)

**Tier S (always-visible Live dashboard):**
1. `kill_switch_halted` per domain — color-coded stat tile
2. `heartbeat_age_seconds` per service/timer — alert when > expected × 1.5
3. Realized PnL today per domain + total ($)
4. Open positions count + gross exposure ($)
5. Reconciliation drift (cents/bps) — highest-cost class of bug
6. RED method per persistent service (request rate / error rate / duration p95)
7. Timer success rate (last run status of all 28 systemd timers)

**Tier A (risk + quality, 1-min refresh):**
8. Daily PnL chart (intraday, per-domain stacked)
9. Rolling 30-day Sortino (Sortino > Sharpe for daily monitoring)
10. Max drawdown today + rolling-30d max DD
11. Slippage decomposition (arrival_price - execution split into spread / impact / opportunity)
12. Adverse selection rate (passive fills moving against us within N seconds)
13. Latency p50 / p95 / p99 of order submit→fill (heatmap, not 3 lines)
14. Model calibration plot (predicted vs realized buckets) with PSI > 0.25 alert
15. LLM budget used per day

**Tier B (diagnostic, query-on-demand):**
16. Per-venue fill quality (rate / partial-fill / reject)
17. NucBox host metrics (USE method) — collapsed row at bottom
18. Strategy regime/state (categorical, NOT continuous probabilities)
19. Trade count + notional traded (last 1h, last 24h)
20. Cumulative-return chart (90d) per domain + benchmark — gut-check

**Deliberately NOT live:** per-trade tables, full order-book snapshots, continuous regime-probability charts (post-trade analysis, not live ops).

## Single-pane-of-glass myth → 4 dashboards

The literature is clear: literal single dashboard is a myth. Modern best practice = **role-aware federation with one entry point**. 85% of enterprise IT leaders report unified observability remains elusive despite investment.

For Sibyl: 4 dashboards.
- **`Sibyl / Live`** — entry point, ~10-12 panels max, kill-switch + heartbeats + today PnL + reconciliation drift in top row
- **`Sibyl / Risk`** — drawdown, Sortino, calibration, slippage, drift; reviewed daily not stared at
- **`Sibyl / Per-domain (templated)`** — Grafana variable for `domain`, drilled into when something looks off
- **`Sibyl / Infra`** — NucBox USE method, service uptime, timer success grid

## Slack ops patterns

**(a) In-message buttons, not URL-only.** PagerDuty/Sentry pattern: Acknowledge / Escalate / Resolve / Snooze inline. App edits the message via `chat.update` to show new state. Avoid alerts that are "go to URL to do anything."

**(b) Slash commands for lookup, buttons for action.** For Sibyl: `/sibyl status`, `/sibyl positions <domain>`, `/sibyl pnl [domain] [period]`, `/sibyl halt <domain>` (with confirmation), `/sibyl resume <domain>`, `/sibyl dryrun <strategy>`.

**(c) Threaded incident channels (Datadog pattern).** Auto-create thread for major events; pin status block at top that auto-updates. For single operator, threads are sufficient.

**(d) Mute/snooze without context loss.** "Snooze 1h / 4h / until tomorrow 9am" buttons on every alert.

**(e) Severity-routed channels.** Three channels: `#sibyl-pages` (critical, @-mentions), `#sibyl-ops` (warnings, silent), `#sibyl-digest` (daily 8am summary).

**(f) The morning digest.** Single Slack message at trading-window start summarizing: yesterday's PnL/Sortino/drawdown, anomalies, today's calendar, LLM budget. Replaces "go look at the dashboard" reflex for 80% of mornings.

## Anti-patterns to avoid (12)

1. **Over-monitoring** — alert on symptoms (SLO breaches), keep causes on the dashboard
2. **Equal-weight severity** — 3 severity levels with different routing
3. **Alert storms** from one root cause — dedup, parent/child grouping
4. **Default thresholds copied from the internet**
5. **Continuous regime-probability charts** — discretize to named regimes
6. **Stat-soup dashboards** (60 panels, no hierarchy) — at most 12 on entry-point
7. **Average latencies** — always p50 + p95 + p99 or heatmap
8. **Forgotten dashboards** — dashboards-as-code in git, kill anything not opened in 90d
9. **Alerts without runbooks** — every alert message includes runbook link or inline summary
10. **Auto-routing without context** — embed last 10min of metric chart + "vs last week" delta
11. **Mixing identity in kill-switch path** — every actuating action writes audit log
12. **The "janky FastAPI page" trap** — Grafana-as-code in git kills this

## ChatOps + local 70B Llama (3 rings)

**Ring 1 — Narrow translators (Honeycomb pattern).**
- `/sibyl ask "why is crypto-domain PnL down today"` → LLM gets metrics catalog + last 6h of high-level metrics, produces structured answer with Grafana deep-link
- `/sibyl explain <alert-id>` → LLM gets alert payload + 15min metrics + runbook + recent logs, produces "here's what likely happened"

**Ring 2 — Anomaly summarization for morning digest.** Cron sweeps yesterday, computes anomalies, feeds structured summary to LLM with prompt "summarize in 6 bullets, flag anything needing attention." Posted to `#sibyl-digest`.

**Ring 3 — Investigative agent on demand.** Lower-priority; build last only if Rings 1+2 prove their worth.

**LLM antipatterns:** don't let LLM execute mutating actions (read-only tools only); don't post LLM speculation without citation pointers; don't replace dashboard with LLM (LLM augments, doesn't replace).

## 7 concrete design recommendations

1. **Kill the FastAPI page; rebuild as 4 Grafana dashboards** — Live entry point, 10-12 panels max
2. **RED method for 8 persistent services + USE method for NucBox**
3. **Move all Grafana dashboards to git** (JSON in repo via existing provisioning)
4. **Rebuild Slack from one-way webhook to real Slack app** — Block Kit messages with inline buttons, 3 channels for severity routing, every actuating action logs to audit table
5. **Add 4 slash commands**: `/sibyl status`, `/sibyl positions`, `/sibyl pnl`, `/sibyl halt` (with confirmation)
6. **Build morning digest first as highest-ROI LLM use** — cron 7:55am, sweeps overnight metrics, calls 70B with strict prompt + structured snapshot
7. **Build Honeycomb-style narrow NLQ tool second**: `/sibyl ask` produces PromQL + Grafana deep-link with right time range

**Skip / deprioritize:** investigative agent (Ring 3), per-trade tables on live dashboard, continuous regime-probability charts, custom ML drift platforms.

## Sources

- [Citadel — quant research on cloud](https://cloud.google.com/transform/citadel-securities-reimagine-quantitative-reseach-cloud-scale-speed)
- [Jane Street — Technology](https://www.janestreet.com/technology/)
- [Two Sigma — Engineering](https://www.twosigma.com/careers/engineering/)
- [Datadog Bits AI](https://docs.datadoghq.com/bits_ai/)
- [Honeycomb Query Assistant](https://www.honeycomb.io/blog/introducing-query-assistant)
- [Grafana RED method](https://grafana.com/blog/the-red-method-how-to-instrument-your-services/)
- [Grafana dashboard best practices](https://grafana.com/docs/grafana/latest/visualizations/dashboards/build-dashboards/best-practices/)
- [PagerDuty Slack integration](https://support.pagerduty.com/main/docs/slack-integration-guide)
- [Datadog Slack integration](https://docs.datadoghq.com/integrations/slack/)
- [Sortino Ratio (CME)](https://www.cmegroup.com/education/files/rr-sortino-a-sharper-ratio.pdf)
- [Implementation Shortfall (Wikipedia)](https://en.wikipedia.org/wiki/Implementation_shortfall)
- [Alert Fatigue — Better Stack](https://betterstack.com/community/guides/monitoring/best-practices-alert-fatigue/)

(Full reference list available in conversation transcript / agent report at session 2026-04-25.)
