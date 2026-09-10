# Plan: GMK round 3 — Ollama saturation + alpha validation + focused new infra

## Context & revised scope

**What changed since the first draft of this plan:**

1. **Both prior alpha plans shipped during round 2.** `prancy-conjuring-boot.md`
   (4 equities items: earnings surprise, Finnhub news, 63-day horizon,
   LambdaRank) and `rippling-roaming-hopper.md` (10 crypto items: BS approximator,
   options-implied wiring, dynamic cost model, HMM selector context, feature
   health enforcement, PIN filter, v14 validation, vol surface flow, Deribit
   paper, directional model) are 14/14 landed. Key commit: `10735e56` "Wire
   7 disconnected crypto alpha components." Equities v6/v7 LambdaRank is live
   (IC=0.139); crypto v14 edge_residual is in production.

2. **VPIN, risk analytics, regime detection, and funding arb all already
   exist as code.** `src/sibyl/risk/vpin_gate.py`, `src/sibyl/monitoring/risk_analytics.py`
   (349 LOC: PortfolioRiskAnalyzer + StressScenario classes), 12+ regime
   modules across `learning/*_regime.py` + `trading/regime_*.py` + Bayesian Stan
   models, `src/sibyl/trading/funding_orchestrator.py` + `funding_harvest.py`.
   The first draft of this plan was proposing to build what already exists.

3. **Operator constraints (this session):**
   - Max 3 new infra items.
   - Max 2 equities items.
   - Homelab (Tier C: Immich/Vaultwarden/Pi-hole/Jellyfin/k3s) is out of
     scope — operator has those elsewhere.
   - "Use Ollama to its fullest extent possible. Headless, tokens/s
     doesn't matter."
   - SEC scout: "research first, keep it." Design doc was written to
     `docs/research/sec_scout_design.md`.

4. **Round 2 was deployed** at session start — 6 systemd timers + 5
   tournament variants are live on GMK.

**The revised shape of round 3** is therefore:

- **Validate** what round 2 shipped (mostly model-soak).
- **Saturate** the existing 70B Ollama install across 37 LLM call-sites.
- **Build** SEC scout (the only net-new ML-centric workload).
- **Orchestrate** existing idle code (vpin_gate, risk_analytics, regime
  modules, funding_orchestrator) into active nightly reporting.
- **Ship 3 new infra** items and only 3: Ollama (done/ongoing), MLflow, JupyterHub.

---

## Item 1 — Ollama deployment + saturation (new infra #1)

### 1a. Deployment (DONE this session)

- ✅ Docker container `ollama/ollama:rocm` running on GMK.
- ✅ AMD Radeon 780M (gfx1103) exposed as gfx1100 via
  `HSA_OVERRIDE_GFX_VERSION=11.0.0`.
- ✅ ROCm compute library detected: 33.3 GiB VRAM available (!).
- ✅ Compose file at `deploy/docker/ollama-compose.yml`.
- ✅ Bound to 127.0.0.1:11434 (behind Tailscale for cross-host access).
- ✅ `OLLAMA_CONTEXT_LENGTH=32768`, `OLLAMA_KEEP_ALIVE=24h`, `OLLAMA_MAX_LOADED_MODELS=2`.

Pulls queued in background:

| Model | Size | Role |
|---|---|---|
| `llama3.3:70b-instruct-q4_K_M` | ~42 GB | Primary reasoning, long-form analysis |
| `nomic-embed-text:latest` | ~250 MB | Embeddings for RAG + semantic cache |
| `llama3.2-vision:11b` | ~8 GB | Chart vision (replaces Claude/OpenAI in `chart_vision.py`) |
| `qwen2.5-coder:32b` | ~19 GB | Code review, PR auto-analysis |

### 1b. Saturate existing 37 LLM call-sites

Sibyl's existing LLM integration spans **37 files**. Most of these already
route through `src/sibyl/llm/factory.get_llm_client()` — a single env flag
(`SIBYL_LLM_BACKEND=local`) switches the default backend to Ollama. Saturation
plan:

**Tier-1 call-sites (flip to local Ollama default, minimal risk):**
- `autopilot/feature_autopilot.py` — already designed to use Ollama.
- `domains/crypto/llm_signals/news_analyzer.py` — news → sentiment/entity/themes.
- `domains/crypto/llm_signals/contract_parser.py` — Kalshi contract text → structured metadata.
- `domains/crypto/onchain_llm.py` — on-chain flow narrator.
- `domains/equities/llm_analyst.py` — equity research notes.
- `domains/equities/llm_zero_shot.py` — zero-shot labeling.
- `domains/equities/options_signals.py` — options chain commentary.
- `domains/economics/llm/fed_statement_analyzer.py` — FOMC minutes, Fed speech parsing.
- `domains/nfl/features/semantic_features.py` — sport-specific (lowest stakes).
- `monitoring/anomaly_explainer.py` — explain metric spikes.
- `monitoring/daily_briefing.py` — morning summary email.
- `learning/trade_reviewer.py` — per-fill rationale + anomaly score.
- `learning/icl_vol_forecast.py` — in-context vol forecasting.

**Tier-2 call-sites (require code review before flip):**
- `agents/trade_overseer.py` — high-stakes, human-in-loop flow.
- `architect/reasoning.py` — architecture / code synthesis.
- `supervisor/analyst.py` — top-level system reasoner.
- `trading/claude_signal_validator.py` — pre-trade safety gate.

**Tier-3 call-sites (keep on Claude/OpenAI for now — quality-sensitive, low-volume):**
- None strictly mandatory, but hold `architect/reasoning.py` on Claude
  until the 70B output quality is soak-tested for 1 week.

### 1c. New opportunistic workloads ("use to fullest")

Net-new batch-inference jobs that were impossible with paid-API budgets:

- **Overnight log review** — `journalctl -u 'sibyl-*'` last 24h → 70B →
  anomaly flag list → Slack webhook. Daily 04:00 UTC.
- **Overnight fill review** — every executed fill yesterday → 70B →
  structured rationale + anomaly score → append to `data/fill_rationale.jsonl`.
- **Kalshi contract bulk reindex** — every active contract → 70B →
  structured metadata (side, thresholds, resolution criteria). Weekly.
- **Weekly PM letter** — 7 days of logs + PnL + fills + regime changes →
  70B → 3-paragraph "weekly report." Saturday UTC.
- **Committee on regime changes** — when any regime module flips state,
  70B writes a 1-paragraph justification post-hoc; appended to regime audit log.
- **Re-score historical filings** — every 6 months, re-run 70B over all
  archived SEC filings in `data/research/sec_raw/` to re-benchmark the
  anomaly scorer as prompts improve. (Cheap on local, pricey on API.)

### 1d. Model routing

Extend `src/sibyl/llm/factory.py` with a simple intent-to-model router:

```
text-long-reasoning  → llama3.3:70b-instruct-q4_K_M
code                 → qwen2.5-coder:32b
chart-image          → llama3.2-vision:11b
embedding            → nomic-embed-text
```

Plus a `model="<name>"` override for callers that want a specific model.

### Files touched

- ✅ `deploy/docker/ollama-compose.yml` (done)
- `src/sibyl/llm/local_client.py` — extend for routing + vision + embeddings
- `src/sibyl/llm/factory.py` — intent-to-model router
- `src/sibyl/llm/__init__.py` — export new helpers
- New: `src/sibyl/llm/batch_jobs/` — the overnight pipelines
- New: `deploy/systemd/sibyl-overnight-{log-review,fill-review,kalshi-reindex,weekly-letter}.{service,timer}`
- `configs/llm.toml` — default backend + routing map

### Verification

- `docker exec ollama ollama list` shows all 4 models.
- `curl -s http://localhost:11434/api/generate -d '{"model": "llama3.3:70b-instruct-q4_K_M","prompt":"hello","stream":false}'` returns in <3min.
- Unit tests for routing map + intent dispatch.
- Feature-autopilot dry-run with `SIBYL_LLM_BACKEND=local` returns valid candidates.

---

## Item 2 — MLflow (new infra #2)

Same as original plan. Postgres backend on the existing sibyl-db-1 (new
schema `mlflow`), artifact store = local filesystem for now (`data/mlflow_artifacts/`).
Wire `retrain_loop.run_once` to log every walk-forward run.

### Files

- `deploy/docker/mlflow-compose.yml`
- `src/sibyl/tracking/__init__.py`, `mlflow_hook.py`
- `src/sibyl/autopilot/retrain_loop.py` — call hook after promotion gate.
- `src/sibyl/cli/autopilot_cli.py` — `sibyl autopilot compare --domain X --last 5`.
- `tests/unit/tracking/test_mlflow_hook.py`

### Verification

After the first real autopilot-retrain fires (Sunday 02:00 UTC), MLflow
UI (GMK:5000 via Tailscale) shows one run per domain with production
vs candidate metrics side-by-side.

---

## Item 3 — JupyterHub (new infra #3)

Single-user via TLJH. Read-only bind-mounts of `data/`, `models/`. Port 443
(Tailscale-only). Conda env pre-loaded with numpy/pandas/duckdb/plotly/shap/
mlflow-client/psycopg2.

### Use cases

- Interactive exploration of tournament leaderboard.
- Ad-hoc queries against sibyl-db-1 via the `research_readonly` role (see below).
- Prompt iteration for SEC scout + feature autopilot against local Ollama.
- Research writeups on alpha findings.

### Files

- `deploy/jupyter/` — TLJH bootstrap, conda env, systemd unit.
- `docs/runbooks/jupyter_first_run.md`.

### Verification

Open Jupyter through Tailscale IP, import `sibyl`, read a parquet,
call Ollama via `localhost:11434`.

---

## Item 4 — Equities validation (max-2 bucket, slot 1)

**Per CLAUDE.md:** v7 is **PRODUCTION** (Rank IC=0.139, IC IR=1.056, hit
rate 89.9%, LightGBM LambdaRank, 252d horizon, 497-feature pool).
**v8c is SHADOW_PRODUCTION** — already in a 4-week soak vs v7 started
2026-04-23, ends ~2026-05-21. **Do NOT interfere with that soak.**

Our validation job is the post-soak canary decision.

- Monitor v8c live paper attribution weekly during the soak.
- On 2026-05-21 (or sooner if v8c Rank IC < 0.08 for 2 consecutive weeks),
  run `sibyl autopilot canary --domain equities` to either promote v8c
  → production or demote v8c → deprecated.
- Write outcome to a dated decision doc in `docs/decisions/`.
- No code changes needed — uses existing canary machinery shipped in
  round 2 (`sibyl-autopilot-canary.timer`).

### Files

- `scripts/equities_v6_validate.py` — one-shot backtest comparison.
- Add a Grafana panel: per-version equities Rank IC over time.
- No new modules; uses existing backtest + tournament infra.

---

## Item 5 — Equities retrain with full Finnhub/earnings (max-2 bucket, slot 2)

**Retrain equities with current feature set.**

- Freshly retrain using current Finnhub news + earnings-drift features
  + 63-day horizon + LambdaRank.
- Verify `earnings_drift_5d/20d` + `surprise_vs_history` appear in
  top-20 feature importance.
- If new model beats v6 by the promotion gate threshold, log to MLflow
  (see item 2) and promote to shadow.

### Files

- Uses existing `sibyl train equities` CLI; no new code.
- New training artifact captured under `models/equities/` (registry auto-registers).

---

## Item 6 — Crypto validation bundle (research-only per ADR-002)

**ADR-002 context:** Crypto prediction-market trading is now research-only.
`LiveTrader(mode='production')` will not route to Kalshi/Polymarket.
The 3 items below are research validation to keep the models healthy
and inform any future re-activation, not live-trading work.

### 6a. Validate crypto v16b (production) stability

- Not v14. **v16b is the current production model** (84.49% acc, AUC 0.934,
  PBO 0.863, regularized).
- Walk-forward backtest v16b vs v15/v14 across 2024-04 → 2026-04.
- Soak in one paper tournament variant for 2 weeks.
- Output: decision doc — "v16b continues to meet research quality bar,"
  or "retrain cycle needed."

### 6b. Stress-test directional converter + options-implied expert

- Unit tests for `DirectionalConverter` forecast → per-strike edge mapping.
- Live paper: verify options_implied expert activates and Dirichlet
  stacker weights stabilize (not over-weighting BS moneyness).

### 6c. Build end-to-end Deribit signal backtest

- Connect `edge_scanner_service` → OCaml `vol_arb` → simulated fills
  on Deribit instruments.
- Compare PnL on BTC/ETH perps vs Kalshi directional on same signals.
- Output: decision doc on whether Deribit should be a live venue in Q3.

---

## Item 7 — SEC scout (uses item 1 Ollama 70B)

Design doc: `docs/research/sec_scout_design.md` (done this session).

### Summary of design

- **Tier-A forms:** 8-K (especially items 5.02 exec departures, 4.02
  restatements, 1.01 M&A), Form 4 opportunistic insider trades, 13D
  ownership, NT-10K/Q late filings, 10-K/10-Q diff (Lazy Prices).
- **Tier-B:** 13G, Form 144.
- **Tier-C (demoted):** 13F (45-day lag kills alpha).
- **Skip:** Form SD, S-1/S-3 (pure noise or inaccessible).
- **Access:** EDGAR full-text search + bulk daily index; custom UA string
  per SEC requirement; 10 req/s cap.
- **LLM:** llama3.3:70b grammar-constrained JSON output. Chunked
  extraction for 10-K size filings (Snowflake/Databricks finance-RAG
  pattern beats raw long-context).
- **Cache:** raw filings forever in `data/research/sec_raw/`, extraction
  JSON keyed by `(accession, prompt_hash)` for cheap reprocessing.
- **Scheduling:** primary 23:00 ET cron after nightly index refresh;
  04:00 ET catch-up for missed items.
- **Alert:** `anomaly_score >= 70` OR watchlist overlap → webhook.
- **Fixtures:** 13 canonical test filings in `tests/fixtures/sec/`.
- **4 open operator decisions** (noted at end of design doc): watchlist
  source, alert channel, LLM budget cap, raw-filing retention policy.

### Files

- `src/sibyl/research/__init__.py`, `sec_scout.py`, `edgar_client.py`, `filing_parser.py`
- `scripts/sec_scout_daily.py`
- `deploy/systemd/sibyl-sec-scout-primary.{service,timer}` + `sibyl-sec-scout-catchup.{service,timer}`
- `configs/sec_watchlist.toml`
- `tests/fixtures/sec/{form_4.xml, 8-K-item-5.02.htm, ...}` (13 total)
- `tests/unit/research/test_sec_scout.py`
- `tests/unit/research/test_edgar_client.py`

### Effort

~3 sessions. Gated on at least the 70B model being fully resident in
Ollama (part of item 1).

---

## Item 8 — Orchestrate existing idle code (code-only; not "new infra")

Ship systemd timers + Grafana panels for modules that already exist but
aren't wired to run on a schedule:

- **vpin_gate** (`src/sibyl/risk/vpin_gate.py`) — nightly reader over
  `data/lob/*/*.parquet`, write summary to `data/vpin/rolling.jsonl`.
- **risk_analytics** (`PortfolioRiskAnalyzer`) — nightly VaR/ES across
  current book + shadow models, write `data/risk/nightly_{date}.parquet`.
- **regime modules** — confirm they're actually gating strategies via
  `contextual_selector` / LinUCB bandit; if not, wire them. Add Grafana
  panel for "current regime per domain."
- **funding_orchestrator** — verify it's running; if not, enable as a
  systemd service. Webhook alerts on cross-venue spread > threshold.

Each one is a ~2-4h slot: systemd unit + short runner + Grafana JSON.

---

## Ordering (shipping phases)

**Phase 1 — Ollama saturation foundations** (this session + next):
- 1a deployment (DONE)
- Wait on model pulls to finish (~1 hour in background)
- 1b tier-1 call-site flip-over + env config
- 1d routing
- Smoke test

**Phase 2 — Tracking + orchestration** (1-2 sessions):
- Item 2 (MLflow)
- Item 8 (orchestrate idle code — vpin/risk/regime/funding)

**Phase 3 — Alpha validation** (2-3 sessions):
- Items 4, 5 (equities), 6a-c (crypto)
- Paper-trade soak + canary promotions

**Phase 4 — SEC scout build** (2-3 sessions):
- Item 7, after 70B is resident + prompt-tested on fixtures

**Phase 5 — Research UX** (1 session):
- Item 3 (JupyterHub)

**Phase 6 — Ollama expansion** (ongoing):
- 1c opportunistic batch workloads (log review, fill review, weekly
  letter, Kalshi reindex)

**Total effort:** 8-10 sessions, 3-4 weeks.

---

## Verification (end-to-end)

- `docker exec ollama ollama list` → 4 models present.
- `SIBYL_LLM_BACKEND=local sibyl autopilot retrain --domain equities
  --dry-run` completes without API errors.
- MLflow UI shows ≥1 run after next autopilot-retrain fire (Sun 02:00 UTC).
- Per-nightly: VPIN summary, VaR parquet, regime state all written.
- Equities v6 paper Rank IC ≥ 0.12 sustained for 1 week.
- Crypto v14 positive Sharpe over 2 consecutive months in paper.
- SEC scout emits ≥1 filing/day on the watchlist after launch.
- JupyterHub opens a notebook, hits sibyl-db-1 via pgbouncer-style conn
  pool, and generates a chart.
- Weekly PM letter lands in Slack Sat 12:00 UTC.

## Don't touch

- Round 2 registry promotion path (additive tracking only).
- T1.4 LOB firehose writer.
- Tournament variant count (5 is what shipped; don't expand until 2
  weeks of leaderboard data).
- Equities v6/v7 registry entries (new models register as shadow, never
  overwrite).

## Known unknowns

- Does ROCm + 780M reliably handle concurrent inference calls (feature
  autopilot + SEC scout + batch jobs at midnight)? Phase 1 smoke test
  must include 3-concurrent-request stress.
- Is 33 GiB VRAM enough for 70B Q4? (Model is ~40 GB. Expect partial
  offload; still functional per operator — tokens/s irrelevant.)
- Kalshi contract bulk reindex at 70B: est ~2-5 min per contract. With
  200-500 active contracts, weekly job takes 5-20 hours. Budget
  accordingly or run across a weekend.
