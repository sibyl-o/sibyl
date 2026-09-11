# Sibyl Stabilization + Flywheel Spin-Up + Online Learning

## Context

Operator's complaint: "the flywheel doesn't seem to be spinning at all yet so it can't pick up momentum." Three parallel exploration agents mapped the failure surface, and the expert panel (Gemini 2.5 Flash + OpenAI o3-mini) reviewed the plan structure. Two clarifying answers from the operator set the scope:

1. **Order**: ship the 6 dashboard-inspection issues first (Phase 0), THEN the flywheel work. Honors the operator's literal request, gets quick wins on the board, and the OCaml/Grafana issues are surgical.
2. **Online learning ambition**: add **true per-sample online learning** (River/Vowpal-style) ON TOP of the current batch-online (CalibrationDriftDetector + walk-forward tournament IC). New infrastructure, gated by guardrails.

**Cardinal rule:** automate INTELLIGENCE (online learning, A/B/N, hypothesis, research, signal fetching). Do NOT automate live trade execution. Auto-promote stays confined to paper. Live equities v7 can only change via explicit operator approval.

**Stage discipline:** consult expert panel → implement → re-consult panel → tests + lint pass → commit + push → deploy. After each phase ships, run dashboard audit to confirm no regressions.

---

## Phase 0 — Dashboard inspection issues 1–6 (surgical fixes, deep on OCaml DX)

**Goal:** clear the 6 visible failures the operator can see RIGHT NOW. Smallest possible diffs. ~2 commits.

### 0a · OCaml DX foundation (HIGH SEVERITY — operator emphasized)

Problem: `contract_edges.json` is 21h stale because `sibyl-edge-scanner.service` is **disabled** on gmk. Also `sibyl-dx-deribit-paper.service` unit file exists in repo but was never copied to gmk's `~/.config/systemd/user/`.

Fixes:
- `ssh gmk "systemctl --user enable --now sibyl-edge-scanner.service"` (after verifying KALSHI_KEY_ID + KALSHI_PRIVATE_KEY exist in `/etc/sibyl/env`)
- Copy `deploy/systemd/sibyl-dx-deribit-paper.service` to gmk's user systemd dir, daemon-reload, enable + start (after verifying DERIBIT_CLIENT_ID + DERIBIT_CLIENT_SECRET in env)
- **Sanity-first**: each unit gets a manual dry-run BEFORE enabling (panel risk: stale credentials → API ban / log flood). Use `--once` flag or short manual invocation.
- Document the **strategy → IPC contract** as a checked-in table at `docs/dx_strategy_ipc_contract.md`. Today the dashboard's "n/a" for `vol_regime.json` / `vol_arb_status.json` / `hedge_weights.json` / `metrics.json` is correct (those files belong to OTHER strategies that aren't running) — but the operator can't tell deliberate-off from broken-config. Make the dashboard's `missing_reason` field per-file map to the contract table, not free text.

### 0b · Stale ingest jobs (Phase 0 lite — if cron found, easy)

Problem: 3 daily fetchers (Fear&Greed, VIX FRED, On-chain BTC) all stopped ~2026-04-16 within 24h. NOT version-controlled — likely a cron on gmk or wrapper script outside `deploy/systemd/`.

Fixes:
- Find the broken scheduler: `ssh gmk "crontab -l"` + grep `/home/sibyl` for fetch wrappers + check `~/.config/systemd/user/timers.target.wants/`
- Port to a versioned `sibyl-ingest-crypto-daily.{service,timer}` in `deploy/systemd/`
- Verify FRED_API_KEY in `/etc/sibyl/env`
- Manual one-shot to repopulate: `ssh gmk "uv run sibyl fetch-data --all --since 30d"`

Allocation (weekly) staleness handled separately — root cause is `sibyl-architect.service` wedged. `ssh gmk "systemctl --user restart sibyl-architect"` + watch journal for OOM signature. If recurring, add memory limit + restart policy.

### 0c · Grafana panel residue + funnel math + Festina cadence

Problem: dashboard inspection found 3 lower-severity issues:
- Sortino + Slippage Decomp panels still show "Loading..." in `sibyl-risk` Grafana dashboard despite the metric declarations being removed in commits `6a5b628b` / `97f66928`. Likely Grafana has cached UI state OR the panels are still in the JSON.
- Alpha funnel "tournament → promotion 400.0%" math bug — divisor mismatch when `promotions > tournament_runs` in the same window
- Festina staleness 4.1d on weekly cadence — minor cadence drift

Fixes:
- Re-grep `sibyl-risk.json` for `sortino_30d` / `slippage_bps` panel residue, drop them, bump version, force Grafana provisioner reload
- `src/sibyl/monitoring/alpha_funnel.py` — clamp conversion calc to `min(promotions, runs) / runs` OR change semantics to "ran enough to fill the queue" boolean
- Festina cadence: read the timer + last-run timestamp; 1d drift is normal, ≥3d is a flag — adjust the staleness threshold in `/api/portal/festina/details` or the page's display-band

### Critical files (Phase 0)
- `deploy/systemd/sibyl-edge-scanner.service` (verify [Install] block; add if missing)
- `deploy/systemd/sibyl-dx-deribit-paper.service` (already exists; needs gmk deploy)
- `deploy/systemd/sibyl-ingest-crypto-daily.{service,timer}` (NEW)
- `docs/dx_strategy_ipc_contract.md` (NEW)
- `src/sibyl/monitoring/decision_support.py` (extend `missing_reason` resolver)
- `deploy/observability/grafana/dashboards/sibyl-risk.json` (drop sortino/slippage residue)
- `src/sibyl/monitoring/alpha_funnel.py` (clamp conversion math)

### Phase 0 verification
- Dashboard audit run on gmk shows no regressions
- `ssh gmk "curl -s http://localhost:8271/api/ipc | jq .stale_files"` returns 0
- `ssh gmk "curl -s http://localhost:8271/api/data-freshness | jq .stale_count"` returns 0
- All Grafana panels render (no "Unknown Plugin", no "Loading..." beyond timing)

---

## Phase 1 — Flywheel Leg 3: unblock Claude CLI subprocess

**Goal:** weekly synthesizer's `claude --print` invocation succeeds. This unblocks HYPOTHESIS ticket production — without this, Phases 2-3 produce no output even after deployment.

**Root cause** (per Explore agent): the systemd unit sources `/etc/sibyl/env` for DB creds but does NOT export PATH to include `/home/sibyl/.local/bin`. Claude binary not found in subprocess context. Plus `~/.claude/sessions.json` may be stale (per existing memory note).

Fixes:
- `scripts/14-daily-lessons-synthesis.sh`: hardcode full binary path: `/home/sibyl/.local/bin/claude --print` (defense in depth — survives PATH issues)
- Apply same to ALL scripts that invoke `claude` from systemd (grep for `claude --print` and `claude -p` in `scripts/`)
- One-shot manual run: `ssh gmk "/home/sibyl/.local/bin/claude --print < /tmp/test.txt"` to confirm binary works in user context
- Clear stale sessions: `ssh gmk "rm -f /home/sibyl/.claude/sessions.json"` (per existing operator memory)
- Re-fire the synth: `ssh gmk "systemctl --user start sibyl-lessons-daily-synth.service"` and tail logs to confirm

### Critical files (Phase 1)
- `scripts/14-daily-lessons-synthesis.sh`
- `scripts/weekly_lessons_synthesis.py` (if it spawns subprocesses)
- Any other `claude` callers in `scripts/`

### Phase 1 verification
- Manual systemd invocation completes exit 0
- New row appears in PG `lessons` table with `kind='synthesis'`
- ≥1 HYPOTHESIS ticket appears in `research_queue` after synthesis

---

## Phase 2 — Flywheel Leg 2: autopilot deploy + anomaly→ticket wiring

**Goal:** `feature_autopilot.timer` fires daily on gmk; anomalies auto-enqueue HYPOTHESIS tickets; tournament gets fresh challengers.

**Root cause** (per Explore agent): `sibyl-feature-autopilot.{service,timer}` defined in repo but **NOT in gmk's `~/.config/systemd/user/`**. Timer never fires. `research_queue` table stays empty. Tournament has only the smoke-test challenger.

Fixes:
- Sync to gmk: `scp deploy/systemd/sibyl-feature-autopilot.{service,timer} gmk:~/.config/systemd/user/`
- `daemon-reload` + enable + start
- Verify: `systemctl --user list-timers | grep autopilot` shows next-fire timestamp
- Wire the **anomaly→ticket** loop: confirm `src/sibyl/learning/anomaly_to_ticket.py` is registered as a PgEventBus subscriber on gmk (per existing memory `project_lessons_flywheel.md`). If not, add `sibyl-anomaly-subscriber.service` as a long-running daemon.
- **Risk mitigation** (from panel): re-enabling autopilot after weeks may trigger backlog processing. First fire should be in `--dry-run` mode (if supported) OR throttled. Watch `sibyl-feature-autopilot.service` first run carefully — abort if memory >2GB or runtime >10min.

### Critical files (Phase 2)
- `deploy/systemd/sibyl-feature-autopilot.{service,timer}` (deploy to gmk)
- `deploy/systemd/sibyl-anomaly-subscriber.service` (verify exists / create if not)
- `src/sibyl/autopilot/feature_autopilot.py` (add `--dry-run` flag if missing)

### Phase 2 verification
- After 1 timer fire: ≥1 row in `feature_store` with `tags=['candidate', 'llm', '<domain>']`
- After 1 settlement event with anomaly: ≥1 row in `research_queue` with `kind='HYPOTHESIS'` and source='anomaly_subscriber'
- Tournament leaderboard gets a non-smoke-test challenger within 7d

---

## Phase 3 — Flywheel Leg 1: OpenClaw orchestration

**Goal:** Telegram bot @sibyl_gmk_bot becomes operator's bidirectional approval surface. Operator messages → research_queue tickets. Sibyl-emitted GATE/HALT actions → Telegram notification.

**Root cause** (per Explore agent): `src/sibyl/chat_ops/telegram_poller.py` is built but **no systemd unit invokes it on gmk**. Zero throughput. `chat_actions` table dormant.

Fixes:
- Create `deploy/systemd/sibyl-openclaw-poller.{service,timer}`:
  - `OnUnitActiveSec=10s` (10s polling for operator responsiveness — Telegram can wait)
  - `ExecStart=/home/sibyl/.local/bin/uv run python -m sibyl.chat_ops.telegram_poller --poll-interval 10`
  - `EnvironmentFile=/etc/sibyl/env` (must contain TELEGRAM_BOT_TOKEN)
- Verify TELEGRAM_BOT_TOKEN in `/etc/sibyl/env` (if absent, operator provides)
- Wire chat_actions → notify chain: confirm `notify_listener.py` (PG LISTEN/NOTIFY consumer) is running so HALT/GATE actions push to Telegram in real time
- Round-trip test: send Telegram message → verify row appears in `chat_actions` table → verify response posted back

### Critical files (Phase 3)
- `deploy/systemd/sibyl-openclaw-poller.{service,timer}` (NEW)
- `src/sibyl/chat_ops/telegram_poller.py` (validate it runs as `python -m`)
- `src/sibyl/chat_ops/notify_listener.py` (confirm it's invoked somewhere)

### Phase 3 verification
- `systemctl --user is-active sibyl-openclaw-poller.timer` returns `active`
- Operator-sent Telegram message lands in `chat_actions` PG table
- Sibyl-emitted halt action lands in operator's Telegram

---

## Phase 4 — True online learning (per-sample updates)

**Goal:** add River-based streaming learners alongside the existing batch retrain loop. Per-sample weight updates without redesigning the existing tournament. Bounded by guardrails so a bad streaming update doesn't poison production.

**Why** (operator's choice): current batch-online (CalibrationDriftDetector + walk-forward IC) is correct but operates on multi-day cadence. Per-sample updates let equities v7 (or a v7-streaming sibling) react inside a session.

Architecture:
- New module `src/sibyl/learning/online_learners.py` wrapping `river` library (already a Sibyl dep candidate per CLAUDE.md core deps)
- Per-domain wrappers: `EquitiesOnlineLearner`, `CryptoOnlineLearner` etc. — each subscribes to `SettlementBus` for per-fill updates
- Output is NOT a replacement model — it's a **streaming residual** that gets blended into the existing batch model's predictions via a learned mixing weight
- **Guardrails (panel-emphasized):**
  - Streaming model only enters production blend after 100+ consecutive non-divergent updates
  - Hard kill: if streaming-batch disagreement Z-score >3σ for 10 consecutive predictions, online learner is auto-paused and operator notified via OpenClaw
  - Streaming weights are persisted per-day so a corrupt day can be rolled back
- A/B/N: spin up `paper_equities_v7_streaming.service` alongside `paper_equities.service` (already running). Tournament IC compares v7 vs v7+streaming-residual over 4 weeks.

Cadence:
- Phase 4a: scaffolding (river dep, base class, SettlementBus subscriber wiring)
- Phase 4b: equities first (most data flowing per-fill)
- Phase 4c: crypto + extending other domains as their fill rates justify it
- Phase 4d: blend gate + dashboard surface (alpha-health page shows per-domain streaming-vs-batch residual)

### Critical files (Phase 4)
- `pyproject.toml` (add `river` to core deps)
- `src/sibyl/learning/online_learners.py` (NEW)
- `src/sibyl/learning/streaming_blend.py` (NEW — mixing weight + guardrails)
- `src/sibyl/domains/equities/streaming_residual.py` (NEW)
- `deploy/systemd/sibyl-paper-equities-streaming.service` (NEW — A/B/N sibling)
- `src/sibyl/monitoring/static/portal/pages/alpha-health.html` (add streaming pane)

### Phase 4 verification
- River dep installs cleanly on gmk
- 24h soak: streaming learner consumes settlement events without crashing
- Tournament leaderboard shows v7 vs v7+streaming after first round
- Guardrail test: inject synthetic divergent updates → confirm auto-pause triggers + Telegram alert fires

---

## Phase 5 — Hardening (paper-equities flap + freshness alerts + auto-promote gate)

**Goal:** stop the noise so future failures are visible.

Fixes:
- **paper-equities flap** (4–5 restarts/h): root-cause the watchdog timeout. Either trader doesn't emit `sd_notify(WATCHDOG=1)` every <30s OR it blocks on Public.com API. Check `journalctl --user -u sibyl-paper-equities -n 200` for the crash signature. Fix in trader OR relax `WatchdogSec=60` → `WatchdogSec=180` if it's just a slow API call.
- **Freshness alert wiring**: add `sibyl-data-freshness-alert.{service,timer}` (30min cadence) that hits `/api/data-freshness` and Telegrams when `stale_count > 0` for >2 cycles. Prevents the next 15.7d silent failure.
- **Auto-promote dashboard gate**: per panel guidance, even paper auto-promotion should be visible. Add a "Pending Promotions" widget on the alpha-health page showing recently auto-promoted models with operator-approve / operator-reject buttons. Only paper — no live exchange routing changes.

### Critical files (Phase 5)
- `deploy/systemd/sibyl-paper-equities.service` (watchdog adjustment)
- `src/sibyl/execution/live_trader.py` (sd_notify if missing)
- `deploy/systemd/sibyl-data-freshness-alert.{service,timer}` (NEW)
- `src/sibyl/monitoring/static/portal/pages/alpha-health.html` (Pending Promotions widget)
- `src/sibyl/monitoring/portal_routes.py` (NEW endpoint for pending promotions)

### Phase 5 verification
- 24h paper-equities uptime with zero restarts
- Manually stale a data source → freshness alert fires within 30min
- Auto-promotion event → Pending Promotions widget shows it; operator-reject button works

---

## Cross-cutting: per-phase commit + panel re-consult workflow

For each phase:
1. Pre-implement panel consult (already done for whole-plan in this plan file)
2. Implement (read-only changes only flagged for operator review; non-destructive deploys via ssh gmk)
3. Run unit tests + ruff check + ruff format check
4. Visual dashboard audit on gmk → expect no regressions
5. **Re-consult panel** with concrete diff + verification output
6. If panel flags issues → fix → re-consult
7. If panel green-lights → commit, push, deploy, monitor 1h
8. Move to next phase

---

## Reused existing utilities (do NOT rewrite)

- `src/sibyl/learning/feature_injection.py` — shared adopted-features helper (Phase 4 streaming blend can reuse)
- `src/sibyl/research/queue.py` — research_queue PG layer (Phase 1-3 produce tickets; reuse)
- `src/sibyl/learning/lessons.py` — lessons store (Phase 1 synthesis writes here; reuse)
- `src/sibyl/learning/pg_event_bus.py` — PG LISTEN/NOTIFY (Phase 4 streaming subscribes to settlement events; reuse)
- `src/sibyl/monitoring/decision_support.py` — HaltContext / recovery hints (Phase 5 promotion gate reuses pattern)
- `scripts/dashboard_visual_audit.py` — existing audit harness (per-phase regression check)

---

## What we're NOT doing (panel discipline)

- NOT touching live equities v7 or any production-routing code
- NOT auto-promoting to a live exchange (paper only)
- NOT redesigning the existing batch flywheel (just unblocking it)
- NOT consolidating OCaml DX strategies into Python (panel risk: scope creep)
- NOT rewriting the dashboard (it correctly reports failures; the failures are upstream)
