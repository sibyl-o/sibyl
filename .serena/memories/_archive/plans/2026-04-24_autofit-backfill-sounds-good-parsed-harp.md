# Plan: GMK round 2 — walk-forward autopilot + A/B tournament + LLM feature autopilot + RL training scaffolding + backup

## Context

Tier 1-3 GMK utilization items shipped earlier this session (13 commits on main, 12 task items completed). Operator now wants to compound that work with items #1-4 from the follow-up menu, plus a decision on backup strategy (item #5 of the same menu).

**Core theme:** turn idle GMK hours into "the trading system improves itself while you sleep" — walk-forward retraining with shadow/canary gating, N-variant paper tournaments, LLM-generated candidate features fed into the next retrain cycle, and a RL execution-agent training harness ready for when the T1.4 LOB corpus matures.

**Intended outcome:** a set of systemd-scheduled pipelines that (a) continuously re-rank models against live performance, (b) auto-halt losers and auto-promote winners with clear rollback, and (c) keep the whole loop auditable (dashboards + digest + audit trail).

## Backup decision (sub-question, resolved before the main plan)

**Answer: borgbackup, 50 GB cap, target retention 7 daily + 4 weekly + 6 monthly.**

Why:
- **ZFS is out.** GMK's root and /home are ext4. Moving to ZFS would require reformatting and restoring, which is out of scope and high-risk for 3 years of trading state. Btrfs conversion is similarly off the table.
- **Working set is tiny:** ~3.75 GB across `/home/sibyl/sibyl/data` (157 MB), `/home/sibyl/sibyl/models` (115 MB), `/home/sibyl/.config` (647 MB), plus a 335 MB PG dump. Excluding `gh-runner` (2.5 GB — reproducible) brings us under 1.5 GB of truly irreplaceable state.
- **Borg + compression + dedup** at 2-5× on mixed parquet/JSON → ~0.5-1 GB per daily snapshot. 17-snapshot policy (7 daily + 4 weekly + 6 monthly) fits comfortably in 20-30 GB. **50 GB cap buys you years of headroom** for dataset growth + off-siting later.
- **Your 150 GB budget is fine but overshoots 3-5×.** Cap at 50 GB locally so the remaining 100 GB stays available for LOB corpus (T1.4) and future model artifacts.

Concrete backup deliverables in the plan below (item #5).

---

## Shared infrastructure (prerequisite for items 1-3)

These three changes unlock all four autopilot items. Ship these first, before item-specific work.

### S1 — Add `shadow_production` lifecycle state to model registry

- **Why:** Items 1 + 2 both need a middle state between `staging` (validation passed, not live) and `production` (real capital routes through it). Today's registry flips directly from `staging` → `production`.
- **File:** `src/sibyl/models/registry.py`
- **Change:** Add `"shadow_production"` as an allowed status in the JSON schema validator + `ModelEntry` typing. Update `promote(model_id, to_status)` to accept the new state. A shadow_production model runs in paper mode, emits attribution, but never routes live orders (the `LiveTrader.get_model_for_domain()` helper must still pick `production`, not `shadow_production`).
- **Test:** extend `tests/unit/models/test_registry.py` — shadow_production state round-trips, promotion flow `experimental → staging → shadow_production → production` is allowed, and a `production` demotes to `deprecated` while `shadow_production` promotes to `production`.

### S2 — Add `model_id` override to paper-trading config

- **Why:** Item 2 (tournament) needs to run variant A vs variant B concurrently on the same domain. Today variants differentiate on strategy params only.
- **Files:**
  - `src/sibyl/config/schema.py` (TraderConfig) — add optional `model_id: str | None` alongside existing `domain` field.
  - `src/sibyl/cli/trading.py` (or wherever `sibyl run --paper` resolves the model) — if `config.model_id` is set, load that specific registry entry; else fall back to the production entry for the domain.
- **Backwards-compat:** existing configs don't set `model_id` → existing behavior unchanged.
- **Test:** extend `tests/unit/config/test_schema.py` + a CLI integration test that passes a config with `model_id=crypto_v7` and asserts the right entry was loaded.

### S3 — Add feature-level validator (lookahead + distribution stability)

- **Why:** Item 3 (LLM feature autopilot) needs a gate to reject hallucinated or lookahead-contaminated features before they reach a trainer.
- **File:** `src/sibyl/learning/feature_validator.py` (new)
- **Class:** `FeatureValidator` with methods:
  - `check_lookahead(df, target_col, feature_col) -> bool` — shifts the target back and verifies the feature correlation doesn't collapse (a feature that only "works" on aligned future data is suspect).
  - `check_distribution_stability(df, feature_col, window=90, max_ks_stat=0.3) -> bool` — rolling KS test between first and last window.
  - `check_variance(series, min_std=1e-6) -> bool` — rejects constants/near-constants.
  - `validate_all(df, target_col, feature_col) -> ValidationReport` — runs all three, returns dataclass.
- **Test:** `tests/unit/learning/test_feature_validator.py` — 8+ tests covering pass/fail paths for each check.

---

## Item 1 — Walk-forward retraining autopilot

### Goal

Weekly systemd job: for each of 7 domains, retrain on latest data, compare head-to-head against current production via walk-forward backtest, promote to `shadow_production` if it wins, and promote `shadow_production` → `production` only after N weeks of out-of-sample dominance.

### Design

- **New CLI:** `sibyl autopilot retrain [--domain crypto|equities|all] [--dry-run]`
- **New module:** `src/sibyl/autopilot/retrain_loop.py`
  - `run_once(domain, config)`:
    1. Snapshot current production model entry from registry.
    2. Run `uv run sibyl train <domain>` subprocess (reuses `_TRAIN_COMMANDS` from `SupervisorRetrainer`).
    3. Register new model as `staging`.
    4. Run `WalkForwardLiveBacktester` twice — once with production model, once with candidate. Compare: rolling-IC, Sharpe, hit rate, max DD, realized-vs-target Kelly.
    5. Apply **promotion gate** (from `configs/autopilot.toml`):
       - Candidate must beat production by ≥5% on at least 2 of {IC, Sharpe, hit_rate} AND not lose on any by ≥10%.
       - If pass → `registry.promote(candidate, "shadow_production")`.
       - If fail → `registry.promote(candidate, "deprecated")` + log reason.
    6. For any existing `shadow_production` model, run weekly canary check: if it has beaten production on rolling attribution for ≥N weeks (default 4), promote to `production`. Otherwise keep shadow or demote if it's actively underperforming.
- **Config:** `configs/autopilot.toml` (new) — domain → {min_improvement_pct, min_shadow_weeks, canary_metric, retrain_cadence}.
- **Systemd:** `deploy/systemd/sibyl-autopilot-retrain.{service,timer}` — weekly, Sunday 02:00 UTC. Per-domain timeout 6h.
- **Dashboard:** new panel on ops_dashboard showing per-domain {production_version, shadow_version, last_retrain, rolling_IC_delta}.
- **Audit trail:** every promote/demote appends to `data/audit_trail.jsonl` (existing mechanism).

### Files

- `src/sibyl/autopilot/__init__.py` (new)
- `src/sibyl/autopilot/retrain_loop.py` (new)
- `src/sibyl/autopilot/promotion_gate.py` (new — pure function on (prod_metrics, cand_metrics, config) → decision)
- `src/sibyl/cli/autopilot_cli.py` (new — Typer subcommand)
- `src/sibyl/cli/__init__.py` — register the new subcommand
- `configs/autopilot.toml` (new)
- `deploy/systemd/sibyl-autopilot-retrain.{service,timer}` (new)
- `src/sibyl/monitoring/ops_dashboard.py` — extend `/api/models` to include shadow/production deltas; new dashboard panel.
- `tests/unit/autopilot/test_retrain_loop.py` + `test_promotion_gate.py` (new, 12+ tests)

### Reuses (no rewrite)

- `SupervisorRetrainer._TRAIN_COMMANDS` dispatcher
- `WalkForwardLiveBacktester` (single-model harness — autopilot runs it twice)
- `ModelRegistry.register` / `promote`
- existing `AuditTrail` for promotion events

---

## Item 2 — Paper-trading A/B tournament

### Goal

Run N parallel paper-trading variants per strategy. Rank by realized 30d PnL + Sharpe. Auto-halt losers (drawdown kill-switch hook), auto-promote winners to `shadow_production` for inclusion in item 1's canary flow.

### Design

- **Variant DSL:** `configs/tournament.toml`:
  ```toml
  [[variants.crypto]]
  name = "crypto_baseline"
  model_id = "crypto_v16b"
  kelly_cap = 0.15
  edge_gate_bps = 25

  [[variants.crypto]]
  name = "crypto_aggressive"
  model_id = "crypto_v16b"
  kelly_cap = 0.25
  edge_gate_bps = 10
  ```
- **Runner:** `scripts/tournament_runner.py` reads tournament.toml, materializes one TOML config per variant under `/tmp/sibyl-tournament/*.toml`, writes per-variant paper state under `data/tournament/<variant_name>/paper_state.json`.
- **Systemd template:** `deploy/systemd/sibyl-tournament@.service` — instance parameter is variant name. Operator enables `sibyl-tournament@crypto_baseline.service`, `sibyl-tournament@crypto_aggressive.service`, etc.
- **Ranking job:** `scripts/tournament_rank.py` runs nightly, reads all `data/tournament/*/paper_state.json`, reads corresponding rec-queue attribution, computes per-variant rolling PnL + Sharpe, writes `data/tournament/leaderboard.jsonl`, and triggers promote/halt actions:
  - Variant with realized DD > `halt_dd_pct` → writes kill-switch halt file (hooks into T1.2 strategy_kill_switch — already built).
  - Variant that beats production on 30d Sharpe by ≥X over at least 4 weeks → registry promote to `shadow_production`.
- **Dashboard:** new `/api/tournament` endpoint returning the leaderboard; widget on `dashboard.html`.

### Files

- `configs/tournament.toml` (new)
- `scripts/tournament_runner.py` (new — materializes variant configs)
- `scripts/tournament_rank.py` (new — leaderboard + promotion)
- `deploy/systemd/sibyl-tournament@.service` (new — systemd template)
- `deploy/systemd/sibyl-tournament-rank.{service,timer}` (new)
- `src/sibyl/monitoring/ops_dashboard.py` — `/api/tournament` endpoint
- `src/sibyl/monitoring/tournament_leaderboard.py` (new — pure rollup, analogous to existing `strategy_attribution.py`)
- `tests/unit/monitoring/test_tournament_leaderboard.py` (new, 8+ tests)
- `tests/unit/scripts/test_tournament_runner.py` (new, 4+ tests)

### Reuses

- S2 (`model_id` in config) — load-bearing.
- `sibyl run --paper --domain X --config /tmp/...` CLI path — untouched.
- `RecommendationQueue` + `compute_attribution` from T3.3/T2.1 shipping — leaderboard is built on top.
- `strategy_kill_switch.halt_file()` from T2.1 — kill rules reused for auto-halt.

---

## Item 3 — Local-LLM feature autopilot

### Goal

Scheduled job: pull latest news / earnings / 10-Q filings → ask local LLM to propose candidate features → validate via S3 → register valid ones in FeatureStore → score in next walk-forward retrain (item 1) → keep top-K by SHAP contribution.

### Design

- **Input sources** (reuse existing fetchers):
  - `src/sibyl/domains/crypto/llm_signals/news_analyzer.py` — wire through `get_llm_client()` so Ollama handles the raw classification.
  - `src/sibyl/domains/equities/llm_zero_shot.py` — same routing.
  - News / headlines already ingested via research scout + crypto news fetcher.
- **Candidate feature generator:** `src/sibyl/autopilot/feature_autopilot.py`:
  1. Fetch last 24h of news/headlines/transcripts.
  2. Prompt Ollama (70B-class) with: "Given these items, propose 3 candidate numerical features that a cross-sectional equity or crypto ranker could use. For each output a JSON object with {name, formula, rationale, expected_sign, horizon_days}." Prompt is structured; parse with strict JSON validator (existing pattern in `claude_cli.py`).
  3. For each candidate, compute the feature on historical data via a **formula DSL** limited to existing columns + arithmetic + rolling windows. No `eval()` — parse the formula into an AST and reject anything non-whitelisted.
  4. Validate via `FeatureValidator` (S3). Reject lookahead / constant / drifted features.
  5. Register valid features in FeatureStore with `tags=["candidate", "llm", domain]`.
- **Scoring loop:** next walk-forward retrain (item 1) reads candidates, trains a variant WITH and WITHOUT them, and reports per-candidate SHAP delta. `scripts/feature_autopilot_score.py` writes `data/feature_autopilot/leaderboard.jsonl` + tags candidates as `accepted` / `rejected` in FeatureStore catalog.
- **Systemd:** `deploy/systemd/sibyl-feature-autopilot.{service,timer}` — daily 04:00 UTC (after item 1 retrains complete).
- **Budget:** Ollama is free; no spend concern. But we cap at 50 candidates/domain/day.

### Files

- `src/sibyl/autopilot/feature_autopilot.py` (new)
- `src/sibyl/autopilot/formula_parser.py` (new — AST-based safe formula evaluator)
- `scripts/feature_autopilot_score.py` (new)
- `deploy/systemd/sibyl-feature-autopilot.{service,timer}` (new)
- `tests/unit/autopilot/test_feature_autopilot.py` + `test_formula_parser.py` (new, 10+ tests)

### Reuses

- S3 (`FeatureValidator`) — load-bearing.
- `src/sibyl/llm/factory.get_llm_client()` (T1.1) — routes to Ollama.
- `FeatureStore.register()` — stable API.

---

## Item 4 — RL execution agent training scaffolding

### Goal

Stand up the training harness so when the T1.4 LOB corpus reaches ≥30 days, the operator runs `sibyl autopilot rl-train` and gets a trained policy that beats TWAP on implementation shortfall.

### Design (scaffolding only; no actual training this session)

- **Training harness:** `src/sibyl/autopilot/rl_trainer.py`:
  - Loads LOB parquet corpus from `data/lob/{exchange}/*.parquet`.
  - Builds `ExecutionState` sequences by walking the order book (via `LOBReplayEngine`).
  - For each synthetic parent order (drawn from realistic distributions): generates reward = –implementation_shortfall_bps. Standard PPO collection + agent.update() loop.
  - Exports trained policy weights via the same binary format as T1.3 deep hedger (`SBDH`-style header + per-layer float32 weights). Stored at `models/rl_execution/v1/weights.bin`.
- **CLI:** `sibyl autopilot rl-train [--epochs N] [--output-path ...]` — gated on corpus_days ≥ config threshold (default 30). Exits fast with clear message if corpus is insufficient.
- **Evaluation:** `scripts/rl_execution_eval.py` replays held-out week vs TWAP baseline; writes per-child-order comparison + summary JSON.
- **Systemd:** `deploy/systemd/sibyl-rl-train.{service,timer}` — weekly Sunday 04:00 UTC, **but disabled by default** (operator enables after confirming corpus is ready).

### Files

- `src/sibyl/autopilot/rl_trainer.py` (new)
- `scripts/rl_execution_eval.py` (new)
- `deploy/systemd/sibyl-rl-train.{service,timer}` (new, disabled)
- `tests/unit/autopilot/test_rl_trainer.py` (new, 5+ tests — synthetic corpus + small-epoch smoke test)

### Reuses

- `RLExecutionAgent` (already has `.update()` for PPO) — load-bearing, not modified.
- `LOBReplayEngine` — consumer of T1.4 corpus.
- T1.3 binary weights format convention — same `SBDH` magic, different layer shape; OCaml-side not needed for this item (RL agent is Python-only).

### Explicit blocker

This ships scaffolding + tests only. Actual first training run requires ≥30 days of LOB captures. Document in README: "Enable `sibyl-lob-capture-*.service` today; enable `sibyl-rl-train.timer` after 30 days."

---

## Item 5 — Backup & DR with borgbackup

### Goal

Daily local backup of all Sibyl state on GMK (working set + PG dump + configs) with automatic retention policy. Enable future off-site shipping without reworking the local flow.

### Design

- **Tool:** borgbackup (via apt). Encrypted, deduplicated, compressed local repo at `/home/sibyl/backups/borg-repo`.
- **Sources** (whitelist — no backup of anything else):
  - `/home/sibyl/sibyl/data/`
  - `/home/sibyl/sibyl/models/`
  - `/home/sibyl/sibyl/configs/`
  - `/home/sibyl/.config/sibyl/`
  - `/home/sibyl/.claude/` (for the memory system + command history)
  - PG dump written to `/tmp/sibyl-pg-dump.sql.gz` at start of each run (ephemeral).
- **Retention:** `borg prune --keep-daily=7 --keep-weekly=4 --keep-monthly=6`.
- **Cap:** 50 GB soft cap. Monitor size in `scripts/borg_backup.sh`; if repo > 45 GB, log warning so operator can adjust retention.
- **Passphrase:** stored in `/etc/sibyl/borg.env` mode 0600 (never committed). Bootstrap doc in README walks through `borg init --encryption=repokey`.
- **Frequency:** daily 03:30 UTC (after autopilot retrains at 02:00 but before feature_autopilot at 04:00).
- **Restore runbook:** `docs/runbooks/restore_from_borg.md` — single-command restore for each data class (PG, models, data dir).

### Files

- `scripts/borg_backup.sh` (new — idempotent wrapper: pg_dump → borg create → borg prune → log summary)
- `deploy/systemd/sibyl-borg-backup.{service,timer}` (new)
- `docs/runbooks/restore_from_borg.md` (new)
- `deploy/README.md` — appended "Backup & DR" section with install + bootstrap + restore commands.

### Reuses

- `sibyl-db-1` Docker container for `pg_dump` — existing infra, untouched.

---

## Ordering & scope

**Ship order (shared infra first, then parallel items):**

1. S1 + S2 + S3 (prerequisites; ~1 session)
2. Item 1 walk-forward autopilot (uses S1; 1-2 sessions)
3. Item 2 A/B tournament (uses S2; 1 session) — can parallel with item 1
4. Item 3 LLM feature autopilot (uses S3 + feature scorer; 1 session) — needs item 1 done for the scoring loop
5. Item 4 RL scaffolding (independent; 1 session)
6. Item 5 borg backup (independent; half session; can be done FIRST since it's smallest and highest-DR-priority)

**Total effort estimate:** 5-6 sessions of focused work. Subagents recommended for items 2, 4, 5 in parallel (all independent file sets) with `isolation="worktree"`.

## Verification (end-to-end)

- **Unit tests:** each new module ships with ≥5 tests. Target ~50 new tests total across the 5 items.
- **S1 integration:** register a shadow_production model, verify LiveTrader still picks production; verify dashboard shows both.
- **Item 1 smoke test:** `sibyl autopilot retrain --domain equities --dry-run` completes end-to-end against a fixture; `--dry-run` skips the actual promotion but prints the decision.
- **Item 2 smoke test:** start two tournament variants in paper mode, run `sibyl run` briefly, verify `/api/tournament` returns both with distinct attribution.
- **Item 3 smoke test:** `uv run python scripts/feature_autopilot_score.py --domain equities --dry-run` emits 5 candidate features, validates each, and logs accept/reject decisions without touching the real FeatureStore.
- **Item 4 smoke test:** `sibyl autopilot rl-train --corpus-dir tests/fixtures/lob_synthetic --epochs 1` trains on synthetic data and exports a weights file.
- **Item 5 smoke test:** `bash scripts/borg_backup.sh --dry-run` computes what would be backed up + reports estimated repo size, no writes.
- **CI:** all existing tests must stay green; self-hosted runner now works per earlier session.
- **GMK soak test:** after deployment, operator lets autopilot + tournament + feature autopilot run for 1 week and reviews the audit trail + dashboard.

## Critical files (modified or created)

- `src/sibyl/models/registry.py` — S1 (add shadow_production state)
- `src/sibyl/config/schema.py` — S2 (add model_id)
- `src/sibyl/cli/trading.py` — S2 wiring
- `src/sibyl/learning/feature_validator.py` — S3 (new)
- `src/sibyl/autopilot/` — entire new subpackage (items 1, 3, 4)
- `scripts/tournament_runner.py`, `scripts/tournament_rank.py` — item 2
- `src/sibyl/monitoring/tournament_leaderboard.py` — item 2
- `src/sibyl/monitoring/ops_dashboard.py` — `/api/tournament`, extend `/api/models`
- `configs/autopilot.toml`, `configs/tournament.toml` — new
- `scripts/borg_backup.sh` — item 5
- `deploy/systemd/sibyl-{autopilot-retrain,tournament@,tournament-rank,feature-autopilot,rl-train,borg-backup}.*` — new
- `docs/runbooks/restore_from_borg.md` — new

## Don't touch

- `SupervisorRetrainer.process_queue()` — load-bearing for the watcher→refit flow. Autopilot is additive.
- `RLExecutionAgent` internals — PPO update logic is complete; only build a data feeder.
- `FeatureStore` catalog atomicity — already solid; only add on top.
- Binary promote-to-production path — new work only touches the staging→shadow_production leg and the shadow_production→production leg. The production→deprecated demotion stays exactly as-is.
