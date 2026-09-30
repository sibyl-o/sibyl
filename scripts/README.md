# Scripts

Utility and diagnostic scripts for development, debugging, and Polymarket wallet operations. Not part of the main `sibyl` CLI -- these are standalone Python scripts run directly.

## Script Inventory

| Script | Purpose | Usage |
|--------|---------|-------|
| `session_start_state.sh` | WIRED as a `SessionStart` hook (`startup\|compact`, timeout 25, PR #2175): inject the ≤8 KB live-state oracle (`sibyl doctor state --brief`) under a hard timeout; on any failure prints one `LIVE STATE: unavailable (…) — gmk facts are UNVERIFIED this session` line; always exit 0. The tracked entry hard-codes `SIBYL_STATE_HOST=gmk`, which is what every checkout gets — **on gmk itself, override it to empty in `.claude/settings.local.json` `env`**, or the host ssh's to itself | `SIBYL_STATE_HOST=gmk scripts/session_start_state.sh` |
| `diagnose_paper.py` | Trace why paper trading produces zero signals | `uv run python scripts/diagnose_paper.py` |
| `run_diag_trader.py` | Run paper trader for 3 cycles with DEBUG logging | `uv run python scripts/run_diag_trader.py` |
| `validate_dirichlet.py` | Validate Dirichlet stacking vs ML-only/BS-only baselines | `uv run python scripts/validate_dirichlet.py` |
| `setup_polymarket_creds.py` | Generate Polymarket API creds from Polygon wallet key | `python scripts/setup_polymarket_creds.py` |
| `test_polymarket_connection.py` | Validate Polymarket API credentials and connectivity | `uv run python scripts/test_polymarket_connection.py` |
| `return_funds_to_ledger.py` | Send USDC + POL from hot wallet back to Ledger | `uv run python scripts/return_funds_to_ledger.py` |
| `swap_usdc_to_usdce.py` | Swap native USDC to USDC.e via ParaSwap (Polymarket requires USDC.e) | `uv run python scripts/swap_usdc_to_usdce.py` |
| `compare_paper.py` | Compare paper trading results across model versions | `uv run python scripts/compare_paper.py` |
| `migrate_registry.py` | Migrate research registry from single JSON to per-category files | `uv run python scripts/migrate_registry.py` |
| `economics_edge_scan.py` | Live edge comparison: model prob vs Kalshi market price for economics contracts | `uv run python scripts/economics_edge_scan.py --min-edge 3` |
| `analyze_vrp_history.py` | Historical VRP analysis from local VIX+SPY parquets (regime patterns, signal frequency) | `uv run python scripts/analyze_vrp_history.py` |
| `paper_vrp.py` | VRP paper trading with full trade lifecycle (FIFO positions, mark-to-market, exits) | `uv run python scripts/paper_vrp.py` |
| `seed_strategy_sleeves.py` | Fail-closed idempotent seeder for the Phase-4 strategy sleeves (manifest-gated, registers `strategy_trials`) | `uv run python scripts/seed_strategy_sleeves.py [--dry-run]` |
| `write_python_strat_returns.py` | Daily NAV/returns tap for the Python sleeves (vrp_harvest_paper, futures_tsmom_mop) onto the sleeve rails | timer `sibyl-strat-returns` (Mon–Fri 22:30 UTC) |
| `write_benchmark_putwrite.py` | Realized-step put-write benchmark series (reserved name `benchmark_putwrite`, never a hypothesis) | timer `sibyl-benchmark-putwrite` (Mon–Fri 22:00 UTC) |
| `write_fill_calibration.py` | Weekly fill-preset calibration report — observed NBBO half-spreads vs the frozen cost presets (protocol §6, measure-only, flag-only breach) | timer `sibyl-fill-calibration` (Fri 23:05 UTC) |
| `paper_economics_live.py` | Economics live paper trading (Kalshi contracts, FIFO fills, Rich display) | `uv run python scripts/paper_economics_live.py` |
| `paper_weather_fx.py` | Weather ForecastEx paper trading | `uv run python scripts/paper_weather_fx.py` |
| `paper_mm_kalshi.py` | Market making paper trader for Kalshi | `uv run python scripts/paper_mm_kalshi.py` |
| `paper_edge_harvester.py` | Edge harvester paper trading | `uv run python scripts/paper_edge_harvester.py` |
| `market_monitor.py` | Live Rich terminal dashboard (equities, crypto, bonds, fear gauges, commodities) | `uv run python scripts/market_monitor.py` |
| `edge_scanner_service.py` | Live edge scanning service (single-exchange + cross-exchange arb with `--arb`) | `uv run python scripts/edge_scanner_service.py --arb` |
| `ingest_insider_edgar.py` | SEC EDGAR insider filing ingestion for equities features | `uv run python scripts/ingest_insider_edgar.py` |
| `ingest_alpaca_prices.py` | Alpaca IEX price ingestion for equities (6yr history, free) | `uv run python scripts/ingest_alpaca_prices.py` |
| `reingest_ticker_prices.py` | Targeted full-history OVERWRITE re-ingest to repair a price-cache scale seam + verify (runbook `price_cache_seam_repair.md`) | `uv run python scripts/reingest_ticker_prices.py --ticker CRWD` |
| `ingest_equities.py` | Equities data ingestion (Polygon/FMP/SEC) | `uv run python scripts/ingest_equities.py` |
| `run_economics_backtest.py` | Economics backtest CLI (183 historical FOMC/CPI events) | `uv run python scripts/run_economics_backtest.py` |
| `batch_vol_surface.py` | Batch SVI vol surface fitting | `uv run python scripts/batch_vol_surface.py` |
| `analyze_crypto_near_money.py` | Near-money crypto contract analysis | `uv run python scripts/analyze_crypto_near_money.py` |
| `paper_health_check.py` | Health check for all paper trading processes (PID, age, state freshness) | `uv run python scripts/paper_health_check.py` |
| `unit_liveness_sweeper.py` | Observe-only unit-liveness sweeper: failed `sibyl-*`/`ibgateway`/`openclaw-gateway` units in BOTH systemd scopes, stale `sibyl-*` timers vs inferred cadence (lifts `auditing/checks/systemd.py` logic), user-manager reachability; delta-based webhook alerts with ~6h re-alert cooldown + recovery notices; state `data/unit_sweeper_state.json`, status `data/unit_sweeper_status.json` | timer `sibyl-unit-sweeper` (system scope, every 15 min) |
| `paper_eval.py` | Paper trading performance evaluation and reporting | `uv run python scripts/paper_eval.py` |
| `paper_analysis.py` | Deep analysis of paper trading results (P&L attribution, signal quality) | `uv run python scripts/paper_analysis.py` |
| `launch_paper.sh` | Launch all paper trading processes (VRP, economics, edge harvester, etc.) | `./scripts/launch_paper.sh` |
| `start_dx.sh` | Start OCaml sibyl-dx derivatives engine | `./scripts/start_dx.sh` |
| `daily_mlb_update.sh` | Daily MLB data ingestion cron script | `./scripts/daily_mlb_update.sh` |
| `train_crypto_v14.sh` | Crypto v14 training wrapper (edge_residual mode + consensus) | `./scripts/train_crypto_v14.sh` |
| `compute_financial_scores.py` | Compute Altman Z, Piotroski F, interest coverage for equities | `uv run python scripts/compute_financial_scores.py` |
| `backtest_dual_momentum.py` | Dual momentum backtest for sector ETF rotation | `uv run python scripts/backtest_dual_momentum.py` |
| `factor_portfolio_rebalance.py` | Factor-based portfolio rebalancing | `uv run python scripts/factor_portfolio_rebalance.py` |
| `build_equities_liquid_universe.py` | Build liquid equities universe from price/volume data | `uv run python scripts/build_equities_liquid_universe.py` |
| `ingest_alpaca_etfs.py` | Alpaca ETF price ingestion (16 ETFs: SPY/QQQ/GLD/TLT/AGG + 11 GICS sectors); daily 06:30 UTC via `sibyl-ingest-etfs.timer` | `uv run python scripts/ingest_alpaca_etfs.py [--start YYYY-MM-DD] [--end YYYY-MM-DD]` |
| `paper_killswitch_daily_reset.py` | Daily UTC-boundary auto-reset for latched paper-trader kill switches; uses `KillSwitch.reset()` + `DrawdownMonitor.reset()` + paper-mode peak rebaseline; daily 00:05 UTC via `sibyl-paper-killswitch-reset.timer` | `uv run python scripts/paper_killswitch_daily_reset.py` |
| `sync_user_units.sh` | Idempotent install of `deploy/systemd-user/*` into `~/.config/systemd/user/`; runs `daemon-reload` once if anything changed; prints enable-hint for newly installed timers. Run after every `git pull` on gmk. | `bash scripts/sync_user_units.sh` |
| `research_equities_robustness_gate.py` | Equities model robustness gate experiments | `uv run python scripts/research_equities_robustness_gate.py` |
| `research_equities_feature_quality.py` | Equities feature quality analysis (NaN rates, correlations) | `uv run python scripts/research_equities_feature_quality.py` |
| `research_equities_hparam_sweep.py` | Equities hyperparameter sweep experiments | `uv run python scripts/research_equities_hparam_sweep.py` |
| `research_alpha_ic.py` | Alpha information coefficient analysis | `uv run python scripts/research_alpha_ic.py` |
| `paper_equities.py` | Equities paper trading via Alpaca API (value model scoring, ValuePortfolioBuilder, state persistence, monthly rebalancing) | `uv run python scripts/paper_equities.py [--lookback-days N] [--dry-run]` |
| `seed_equities_challenger.py` | Seed a computable `feature_subset` smoke challenger into the equities tournament (drops lowest-importance features from v7, registers + enqueues a `TOURNAMENT_RUN` ticket) — proves score differentiation, not the v1.1 merit-promotion exit | `uv run python scripts/seed_equities_challenger.py [--drop-bottom N] [--dry-run]` |
| `propose_underused_equities_features.py` | Deterministic proposer (approach B): sweep v7's under-used (computable-but-pruned) extractor features into `feature_additions` challengers, `--budget` at a time, idempotently — complements the LLM synthesizer | `uv run python scripts/propose_underused_equities_features.py [--budget N] [--dry-run]` |
| `setup_gh_dashboard.py` | One-time idempotent creation of the 7 release Milestones, `release-gate` label, 6 GH Projects (v2) + fields, and 7 release-gate tracking issues (design: `docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md`; operator guide + troubleshooting: `docs/runbooks/gh-projects-milestones-dashboard.md`) | `gh auth refresh -s project` (once, interactive) then `uv run python scripts/setup_gh_dashboard.py` |

## Categories

### Diagnostics

Scripts for debugging the paper trading pipeline:

- **`diagnose_paper.py`** -- Simulates one prediction+pricing cycle end-to-end, printing what each component (data fetcher, price service, model, strategy) produces. Used to trace zero-signal bugs.

- **`run_diag_trader.py`** -- Runs the actual LiveTrader for 3 cycles with DEBUG logging enabled on key modules (directional strategy, price feed, paper client). Useful for seeing the full async flow.

- **`validate_dirichlet.py`** -- Runs CryptoBacktester comparing Dirichlet-combined predictions against ML-only and BS-only. Exits 0 if both Brier and Kelly ROI improve, 1 otherwise.

### Polymarket Wallet Operations

Scripts for managing the Polymarket hot wallet on Polygon:

- **`setup_polymarket_creds.py`** -- One-time setup. Prompts for your Polygon private key, derives CLOB API credentials (apiKey, secret, passphrase) via L1 auth, prints env vars for `.env`.

- **`test_polymarket_connection.py`** -- 5-stage connectivity test: env vars present, Gamma API (public), CLOB API (public orderbook), authenticated balance, authenticated positions.

- **`return_funds_to_ledger.py`** -- Sends all native USDC and remaining POL (minus gas) back to the Ledger Polygon address. Dry-run by default, `--execute` to send.

- **`swap_usdc_to_usdce.py`** -- Polymarket requires bridged USDC.e, not native USDC. Uses ParaSwap aggregator API (no API key) to find the best DEX route. Dry-run by default, `--execute` to swap. Optional `--amount` to swap partial balance.

### Paper Trading

Scripts for paper trading across different strategies:

- **`paper_vrp.py`** -- VRP (Variance Risk Premium) paper trading. Sells volatility when VRP is elevated. Full trade lifecycle: VIX-derived synthetic contract pricing, FIFO position tracking, Kalshi-style fees, profit take (50%) / stop loss (200%) exits, mark-to-market P&L. Uses yfinance live data with FRED parquet fallback. `--once` for single eval, `--reset` to start fresh.

- **`paper_economics_live.py`** -- Economics paper trading against live Kalshi contracts. Discovers real contracts via market scanner, computes model edge vs market mid, records trades with FIFO fills, updates unrealized P&L, Rich terminal display.

- **`paper_weather_fx.py`** -- Weather paper trading via ForecastEx/IBKR.

- **`paper_mm_kalshi.py`** -- Market making paper trader for Kalshi.

- **`paper_edge_harvester.py`** -- Edge harvester paper trading.

- **`paper_equities.py`** -- Equities paper trading via Alpaca API. Scores the full S&P 500 universe with the LightGBM value model (v7/v8), applies quality filtering via `ValuePortfolioBuilder`, and submits equal-weight market orders to Alpaca's paper trading environment. State persistence (JSON), monthly rebalancing, `--lookback-days` for feature window, `--dry-run` for signal-only mode.

### Monitoring

- **`market_monitor.py`** -- Live Rich terminal dashboard for tmux pane. Tracks SPY, QQQ, IWM, VIX, Crude Oil, Gold, Defense ETF, DXY, BTC, ETH, TLT, 10Y Yield. Shows stress indicators (ELEVATED/PANIC VIX, OIL SPIKE) and inline VRP paper status. Polls yfinance every 60s. `--interval 30` for faster refresh.

- **`edge_scanner_service.py`** -- Continuous edge scanning. Single-exchange mode (default) or cross-exchange arb mode (`--arb`). Writes `contract_edges.json` + `arb_opportunities.json` for OCaml consumer.

### Data Ingestion

- **`ingest_insider_edgar.py`** -- SEC EDGAR Form 4 insider filing ingestion for equities feature extraction.

- **`ingest_alpaca_prices.py`** -- Alpaca IEX price history ingestion. 6yr free history, split+dividend adjusted.

- **`ingest_equities.py`** -- Multi-source equities data ingestion (Polygon, FMP, SEC).

### Research

Scripts for experimental analysis and model development:

- **`research_equities_robustness_gate.py`** -- Equities model robustness gate experiments (auto-detect mode, per-window AUC).
- **`research_equities_feature_quality.py`** -- Feature quality audit (NaN rates, correlations, importance).
- **`research_equities_hparam_sweep.py`** -- Hyperparameter sweep for equities XGBoost.
- **`research_alpha_ic.py`** -- Information coefficient analysis for alpha signals.
- **`backtest_dual_momentum.py`** -- Dual momentum sector ETF rotation backtest.

### Shell Scripts

- **`launch_paper.sh`** -- Launches all paper trading processes (VRP, economics, edge harvester, etc.) with PID tracking and log rotation.
- **`start_dx.sh`** -- Start OCaml sibyl-dx derivatives engine (opam env, dune build, paper mode).
- **`daily_mlb_update.sh`** -- Daily MLB data ingestion cron job.
- **`train_crypto_v14.sh`** -- Crypto v14 training wrapper (edge_residual + consensus flags).

### Research-loop scripts (Apr 2026)

| Script | Purpose | Used by |
|--------|---------|---------|
| `check-deploy-extras.sh` | Drift detector: enforces deploy.conf only references `--extra prod` and prod covers every imported extra | run pre-commit / in CI; manual after pyproject.toml prod edits |
| `research_digest.py` | Render last-24h research-loop activity as Markdown/JSON; thin CLI over `sibyl.research.digest_renderer` | `deploy/claude-routines/11-research-digest.sh` (daily Telegram) |

### CI / infra guards (May 2026 audit)

| Script | Purpose | Used by |
|--------|---------|---------|
| `gh_cache_gc.sh` | Keep GitHub Actions cache under the 10GB per-repo limit by deleting redundant entries per (runner, flavor) group; dry-run by default, `--apply` to delete | CI cache GC / manual |
| `ci_green_check.sh` | Shared CI-green gate: checks EACH gating workflow (`CI` + `Test`) for a commit and requires ALL green; exit 0/1/2 for green/red/unverifiable | deploy gate / manual `ci_green_check.sh <sha> [repo]` |
| `check_smoke_paths.sh` | Lint: verify every pytest smoke-test path referenced by deploy scripts resolves to a real file/dir (reds the PR before a deploy bricks) | CI workflow-lint / pre-commit |
| `check_risk_pct_units.py` | Fail-closed lint: `[risk]` fraction keys (`max_position_pct`, `max_exposure_pct`, `max_concentration`, …) must be in (0, 1]. Both risk paths treat them as FRACTIONS — OCaml's `config.ml` does a bare `Float.of_string` with no `/100` — yet 14 configs shipped whole percents (`8.0`, `40.0`, `70.0`), so the caps read as 800%-7000% and never bound at any equity value (#1859: `max_exposure_pct = 40.0` on the ~$100k Alpaca account is a $4M ceiling). Allowlist-scoped, not a `*_pct` name pattern, and `[risk]`-section-scoped (the same key is a genuine percent in `strategy_manifest.toml`); scans BOTH `configs/` and `ocaml/configs/`; flags quoted/non-finite/non-positive values too, and an unparseable file is an ERROR rather than a skip. Exit 0 clean / 2 detected / 1 broken | `just pre-push` + `.github/workflows/test.yml` |
| `check_prereg_collisions.py` | Fail-closed registration-collision lint over `docs/preregistration/` — one ACTIVE doc per amendment number, `(lane, ordinal)` identity so child amendments never collide with their base (#2119/#2123); `just pre-push` + CI |
| `format_candidate_comment.py` | Render the candidate-backtest PR comment body from a verdicts JSON file (extracted from a workflow heredoc) | `.github/workflows/candidate-backtest.yml` |
| `retire_legacy_guards.sh` | One-shot: retire the two legacy global session guards, leaving `_claude_git_pretool.sh` as the single enforcement layer | operator, post session-isolation merge |
| `test-session-guards.sh` | Regression test for the sibyl session guards against a throwaway `/tmp` repo; run after editing any guard | manual / pre-commit |
| `_session-prepush-gate.sh` | Native git `pre-push` hook: fast ruff (check + format) gate before a push reaches CI; fail-open, bypass `--no-verify`. Installed per-worktree by `install-session-hook.sh` | git pre-push hook |
| `worktree-gc.sh` | Safely sweep MERGED `claude/*` worktrees, skipping the current session's by construction (squash-merge aware via `gh`); dry-run default, `--apply` to act | manual |
| `verify_release_criteria.sh` | Scorecard for the 12 mechanical ADR-006 v1.0-GA criteria (PASS/FAIL/WARN/SKIP); gmk-side checks ssh-wrapped (SKIP, never fake-PASS); `--v11` runs the ADR-026 v1.1 readiness scorecard — R1–R4 per domain + ANCHOR (≥1 anchored domain), then the nine M-criteria as consequences (VOID on an unanchored domain) | `just release-check [--remote gmk] [--at-cut]` / `just release-check-v11` |
| `sync_release_gate.py` | Parse `verify_release_criteria.sh` output and sync PASS/FAIL/WARN/SKIP into the "Release Ladder" GH Project via `gh api graphql` (not `gh project *` — fine-grained PATs can't pass that subcommand's client-side scope preflight, cli/cli#9403; design: `docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md`; operator guide + troubleshooting: `docs/runbooks/gh-projects-milestones-dashboard.md`) | `scripts/verify_release_criteria.sh --v11 \| uv run python scripts/sync_release_gate.py --rung v1.1` |
| `git_skip_worktree_seeds.sh` | `git update-index --skip-worktree` the 5 committed-but-runtime-mutated `tournament_state_*.json` seeds on prod so flywheel rewrites don't dirty the gmk checkout | `deploy-local.sh` Step 2.6 / once per fresh prod clone |

### Session, sync & ops tooling (added 2026-07-22 `/sync` pass)

Referenced elsewhere in `CLAUDE.md` but previously absent from this inventory (`scripts/` has grown to ~421 files, 410 of them at the top level; this closes the gap for the ones with standing cross-references, not a full re-inventory):

| Script | Purpose | Used by |
|--------|---------|---------|
| `new-claude-session.sh` | Bootstrap a new Claude Code session in an isolated git worktree (branch/hooks/signing setup) | `sibyl <tag>` shell alias |
| `end-claude-session.sh` | Tear down a session started by `new-claude-session.sh` — push, remove worktree, deregister, optional `--pr` | `sibyl <tag>` session teardown |
| `check_timer_timezones.py` | Fail-closed lint: every `OnCalendar=` that encodes a wall-clock rule must name its zone, and must name the SAME one its own prose does. systemd evaluates a bare `OnCalendar=` in the HOST zone (gmk is `America/New_York`), so `sibyl-paper-futures` documented as "09:30 ET ≈ 14:30 UTC" fired 14:30 ET — five hours after the open it exists to hit; measured 2026-09-05, 93 of 189 units carried no zone token. Compares schedule-zone against prose-zone ASYMMETRICALLY: a zoned schedule is wrong only where it disagrees about the SAME clock time (so "after CME pit close (16:00 CT)" beside an 18:00 schedule is a fact about the world, not a claim), while a bare schedule is wrong wherever the prose stamps any time with a zone (the shipped defect wrote "09:30 ET ≈ 14:30 UTC" over a bare `14:30` — the author converting, and getting it wrong). An unresolved case takes an EXPIRING `TZ-DEFERRED(YYYY-MM-DD)` waiver, never a comment. Known limit: a comment that SPELLS OUT a wrong spec to warn against it reads as a claim — describe the wrong configuration instead. Exit 0 clean / 2 detected / 1 broken. Presence is checked with NO shape exception (`daily`/`hourly`/`*:0/N` were excused for having no `H:MM` — 17 of the 42 found in #2117), the paired `.service` counts as the unit's prose (3 units hid a UTC claim there), and the missing-zone inventory is a RATCHET over `scripts/timer_zone_baseline.txt` (empty by construction; identity is rule + path RELATIVE to the scanned root + spec text) rather than a `--strict` flag nothing passed. Panel-review fixes 2026-09-16: `Timezone=` is NOT a systemd directive (`systemd-analyze verify` -> "Unknown key 'Timezone'") and is now a finding rather than something that satisfied the zone requirement; the named zone must exist in the tz database (a typo'd zone stops the timer firing at all); a scan covering ZERO units exits 1 BROKEN, since one walk now feeds both the check and its summary line | `just pre-push`, `test.yml` lint |
| `sync_stats.py` | Regenerate the Stats lines in `CLAUDE.md`/`README.md` from live repo counts (`--check` for CI drift-gate, `--apply` to write) | `just stats` / `just stats-fix` / `/sync` |
| `gen_module_map.py` | Generate `docs/MODULE_MAP.md` — one row per `src/sibyl/` package (purpose from its own docstring/README, tracked `.py` count, systemd units whose `ExecStart` references it); a DERIVED view stamped with git SHA, never an authority (`--check` drift gate, `--apply` to write) | `just module-map` / `just module-map-fix` / `just pre-push` / CI `lint` |
| `_claude_hook_common.py` | Shared plumbing for the Python Claude Code hooks: stdin payload, project dir = payload `cwd` → `$CLAUDE_PROJECT_DIR` → cwd, slug → `$CLAUDE_CONFIG_DIR/projects/<slug>`; the session transcript by payload `transcript_path` else `<slug>/<session_id>.jsonl` (worktree slug then main — NEVER newest-by-mtime, that is the other session's), hook-owned state files ALWAYS under the MAIN checkout's slug; transcript tail readers (`recent_tool_uses(tool_name=…)` filters before it windows), guard-style block banner, `run_fail_open` (a crash is a `hook_error` row, not just stderr) | the `_claude_*` / `citation_lint` hooks below |
| `_claude_memory_write_gate.py` | PreToolUse(Write) hook: blocks a NEW auto-memory `.md` (under `$CLAUDE_CONFIG_DIR/projects/<slug>/memory/`) that is empty ("a lesson is never empty" — the Edit-bypass), that shares a content signature with an existing file at Jaccard ≥ 0.5 of the full content-word sets (below that: a stderr near-duplicate note), or whose `feedback_*` description carries an anchored class phrase ("provenance or flag", "quote the oracle", …) and is not that class's canonical file — "Edit that file instead; a lesson gets a sequel section, not a sibling"; lazy index under a 6 s budget (over ⇒ signature rule skipped, `just memory-index`); fail-open, bypass `SIBYL_MEMORY_GATE_DISABLE=1` | `.claude/settings.json` |
| `memory_signature_index.py` | The signature recipe + atomic `<memory dir>/.signatures.json` index behind the write-gate; `content_tokens`/`jaccard` for the collision confirmation; `--rebuild` (`just memory-index`), `--report-duplicates [--near J]` (how the operator collapses the 21-name lesson family) | write-gate / operator / `just memory-index` |
| `_claude_compact_reinject.sh` | SessionStart(`compact`) hook: after a compaction re-injects the head of `MEMORY.md` (first 6 KB — the index is newest-first) + ONE `.claude/handoff/<today>/` file chosen by a stable preference (`progress.md` → newest `*_record.md` → newest `.md` ≤ 10 KB; never "newest by mtime", which after a panel round is the 70 KB raw dump), 2.5 KB of it; total output hard-capped at 9,500 chars (the ~10,000-char hook-stdout cap is UNVERIFIED, designed-to regardless); jq-free source guard — the harness's "file state is current" claim after an Edit is FALSE once the Read was evicted | `.claude/settings.json` |
| `citation_lint.py` (+ `citation_lint_vocab.txt`) | Stop hook, WARN-ONLY: flags assertions about system state (`SIBYL_*=`, unit names, merged/closed/reverted, comma-grouped counts, SHAs with a digit AND a letter) whose sentence carries no word-bounded `UNVERIFIED` and whose paragraph / ±400 chars hold no quoted tool result (a fenced block with `$`/`name=value`/`file:line`/table shapes, or an inline span with a `$ ` prefix or `file:line` — `` `x=1` `` is decoration); evidence is per-claim, never per-message; an empty message is a stderr "lint skipped" note; vocab comments are `##` only; logs `{ts,n_flagged,samples}` to the main checkout's `citation_lint.log`; `--self-test` | `.claude/settings.json` |
| `_claude_action_predicates.sh` | The PreToolUse(Bash) entry point `.claude/settings.json` registers: greps the payload for `gh pr merge` / `safe-merge` / `gh issue create` / `systemctl` and exits 0 without starting Python otherwise (a Python start-up on every Bash call for a ~0.1% match rate was the cost); on a hit it `exec`s `_claude_action_predicates.py` with the payload on stdin, so exit codes and stderr are the Python hook's own | `.claude/settings.json` |
| `_claude_action_predicates.py` | The predicates behind the pre-filter above (runs beside `_claude_git_pretool.sh`, in parallel): `gh pr merge <N>`/`safe-merge <N>` needs a `PANEL-VERDICT: MERGEABLE head=<full sha>` record for the CURRENT head (contract in `docs/CI_GATES.md`; explicit PR number required, `--auto` and push-then-merge blocked, `gh` unavailable = BLOCK); `gh issue create` needs a `gh issue list --search` in a PRIOR Bash call (last 40); a mutating `systemctl` verb ON gmk (`ssh …gmk`, `-H gmk`) needs the unit's state read on gmk first (same command joined by `&&`, or the last 10 Bash calls); matchers are command-position anchored over a quote-masked command; blocks → the main checkout's `hook_blocks.log`; fail-open on crashes and on a missing transcript (logged), bypass `SIBYL_ACTION_PREDICATES_DISABLE=1` | `_claude_action_predicates.sh` |
| `zombie_check.sh` | Detect zombie/orphaned Sibyl paper-trader processes | manual / incident diagnosis |
| `audit_unit_drift.py` | Audit user-scope vs system-scope systemd unit installs on a host for cross-scope drift | `just audit-wiring` / gmk operator checks |
| `audit_account_bindings.py` | External-oracle audit: asks the BROKER which account each engine is actually authenticated to (`monitoring/account_binding.py`'s `audit`/`effective_env_file`); `UNRESOLVED_ACCOUNT` is a FAILURE, never a pass | `sibyl-account-binding-audit.timer` (08:30 ET, `Persistent=true`, #1582/#44) |
| `install_post_merge_hook.sh` | Install the git post-merge hook that restarts stale daemons after `git pull` (run once per daemon host, e.g. gmk) | one-time gmk setup |
| `restart_stale_daemons.sh` | Restart Sibyl daemons (user + system scope) running stale code after a `git pull`, staggered/soak-safe | post-merge hook / `/gmk` skill |
| `run_deep_hedger_cycle.py` | Deep-hedger training cycle: calibrate → train(staging) → evaluate → gate → promote (ADR-012) | scheduled/manual deep-hedger runs |
| `migrate_json_to_pg.py` | One-time migration of JSON-backed registries into PostgreSQL (ADR-011 PG cutover) | one-time, post `alembic upgrade head` |
| `test_ibkr_connection.py` | Smoke-test the IBKR (IB Gateway/TWS) connection and validate the local socket | manual IBKR connectivity check |
| `build_futures_continuous_parquet.py` | Build the continuous-futures parquet series feeding TSMOM (ADR-003 Phase 1) | manual rebuild after `cleanup_models`-class parquet loss |
| `install_r_worker_deps.sh` | Install the warm R worker's accelerator + strategy packages into the user R library | gmk R-worker provisioning |
| `check_mlb_live_secondary.py` | ADR-025 §4 live-secondary promotion check (MLB/NHL forward gate vs anchor/market baseline) | manual operator run |
| `write_options_sleeve_returns.py` | Oneshot: options trade log → per-strategy sleeve NAV → returns → tournament + scoreboard | `sibyl-options-sleeves.{service,timer}` |
| `sync_rstrat_roster.py` | Regenerate `r_strategies/README.md`'s theme-grouped roster tables from `roster.toml`'s `edge`/`pkg` fields (`--check` for the drift gate, `--apply` to write); a sleeve missing either field renders `*(undocumented)*` | `just rstrat-roster` / `just rstrat-roster-fix` / `/sync` |
| `incident_sweep.py` | `flock` single-flight driver for `monitoring/incident_reconcile.py` — recovery-close → TTL close → PG↔GitHub reconcile (gmk has no inbound webhook, so this sweep is the only thing that ever observes an operator's manual GitHub close). The ONLY caller passing `allow_create=True`, so it is the sole place in the system that can mint a GitHub issue (capped `max_creates=5` + consecutive-failure breaker). Flag-gated: exit 3 no-op unless `SIBYL_INCIDENTS_{ENABLED,GITHUB}` + a token are set | `sibyl-incident-sweep.timer` (boot + every 10 min) |
| `run_settlement_reconciler.py` | M5 aged-open backstop (ADR-026): back-fills `alpha_event_ledger` rows the live settle sweep missed — cache replay, then one bounded Kalshi bulk-API attempt; quarantines only API-checked contracts, never price-derives a settlement | `sibyl-settlement-reconciler.timer` (daily 14:30 UTC, `--execute`) |
| `backfill_prob_convention.py` | pconv PR-2: label the PROVABLE history of `alpha_event_ledger.prob_convention` (migration 071). The rules are the adjudicated measurement table's (`docs/process/2026-09-24-prob-convention/q3_classify.sql`, drift-locked both ways) and use identity and time only, never `predicted_prob`. It labels only rows still `'unknown'`, in bounded batches, each stamped `backfill:<rule>@<sha>`, and `--revert-basis` undoes exactly one rule's rows. Rows after `PROOF_HORIZON` (set to 071's deploy restart) stay `unknown`, and `--apply` refuses while it is unset | operator, dry-run by default: `.venv/bin/python scripts/backfill_prob_convention.py [--samples N] [--apply] [--revert-basis B]` |
| `backfill_realized_value.py` | Fill `alpha_event_ledger.realized_value` (migration 046's TRUE observed scalar) for MLB/NFL. The value is the signed margin from the contract's side, fetched from the upstream box score (statsapi / ESPN) rather than joined from our own tables, because the R ingest filed late games under the UTC day. Idempotent: every write is `IS NULL`-guarded, so a caught-up run writes nothing. Exit 2 means a recorded `outcome` contradicts the box score (#2281) | `--domain {mlb,nfl,all} [--apply] [--json PATH] [--limit N]` (dry-run default); NFL on `sibyl-nfl-realized-value.timer` (daily 06:20 America/New_York, `--domain nfl --apply`, #2305) |
| `remediate_weather_from_venue.py` | Make the weather scoring population agree with the venue that settled it (#2291). It rewrites a row's `outcome` only from a USABLE determination (`fetch_error IS NULL`, `attachment='confirmed'`, non-empty result) that the venue has FINALIZED, and refuses tickers whose usable captures contradict each other. `--quarantine-proven-gone` quarantines only rows the venue itself disclaimed (a `404` capture and no usable determination); holding no capture is not that proof. `--capture-missing` asks the venue about uncaptured settled contracts and keeps asking until a finalized capture lands (#2326) | operator, dry-run by default: `.venv/bin/python scripts/remediate_weather_from_venue.py [--capture-missing] [--quarantine-proven-gone] [--apply] [--json PATH]` |
| `check_determination_agreement.py` | Does our scored outcome agree with the VENUE's own determination? (ADR-031 §1.1, #2278) Compares `alpha_event_ledger.outcome` against `venue_determination.venue_result`; a settled row with no usable determination is a FAILURE, not an excluded row. Exit 0 PASS / 2 FAIL / 3 INSUFFICIENT / 1 the script itself failed | `scripts/verify_release_criteria.sh` R1 (coverage only); operator: `uv run python scripts/check_determination_agreement.py [--domain weather] [--since-hours 720] [--json PATH]` |
| `check_r3.py` | R3/weather (ADR-026 §"R3 for a domain traded only on paper"): account reconciliation of the two paper weather books. Leg (b) per settle over 30 days (the #2358 engine, `reconcile_book`), positions on finalized markets, and the all-history cash identity; leg (a) NOT APPLICABLE. Floor ≥60 reconciled settles on ≥7 UTC dates; stale >72h is INSUFFICIENT. Read-only; `--json <path>`. Exit 0 PASS / 2 FAIL / 3 INSUFFICIENT / 1 the script itself failed | `scripts/verify_release_criteria.sh` R3/weather (gmk's deployed copy, R1's pattern) |
| `r2_weather_psql.cmd` | Not a script: the ONE psql command line (`docker exec -i sibyl-db-1 psql … -f -`, read-only transaction) that both readers pipe `docs/adr/026-r2-weather.sql` through, so the scorecard's `R2/weather` and the weather promotion gate's G6 read one instrument (RSI PR-3b, #2372) | `scripts/verify_release_criteria.sh` (`R2_PSQL`); `src/sibyl/research/weather_r2.py` (`R2_PSQL_FILE`) |
| `quarantine_borrowed_ensemble_rows.py` | Quarantine the 26 `weather_v2` ledger rows the weather-ensemble book borrowed before #2357's identity-scope fix: identity recovery took paper-weather's open rows and wrote the ensemble's P&L onto them (net 744,489¢). Non-destructive (a reversible flag; no field rewritten). REFUSES unless every row still matches its measured fingerprint (contract, `weather`, `weather_v2`, borrowed gross); the UPDATE re-asserts it, one transaction, rowcount 1 per row. Skips its own quarantine; never overwrites another. Run AFTER the #2357 fix is deployed | operator, dry-run by default: `.venv/bin/python scripts/quarantine_borrowed_ensemble_rows.py [--apply]` |
| `tournament_round.py` | Per-domain research-tournament round runner: drains `TOURNAMENT_RUN` tickets (or scores `--all-active`), records the round and runs `auto_promote_eligible`. It refuses before anything runs, rc 1, naming the fix, when a tournament whose bar is not external has no bar and cannot make one this run (no baseline challenger, an inactive one that never scored, or an ambiguous two), and, for weather, whenever its baseline is inactive; the weekly run records the refusal for the v1.1.1 probe. Equities' external metadata bar never refuses and is never told to seed. Weather only: `--register-weather-family --models-root <ABSOLUTE>` registers the committed `FAMILY_THETAS_V1` before scoring. It is idempotent and registers nothing if the list no longer matches its sha (RSI PR-5 #2344). Weather refuses ticket mode (rc 2, before anything is read or written): this script runs weather only with `--all-active`, the weekly unit's mode. That is the mode, not the cadence, and the script is not the v3 state's only writer: `seed_tournament_challengers.py` registers `weather_v2_baseline` through `get_tournament` | `sibyl-tournament-round@<domain>.timer` (weekly, Mon 02:30 America/New_York, `--all-active --window-days 7`); weather via the `rsi-weather-family.conf` drop-in |
| `resolve_playbook_applications.py` | The missing half of the procedural-memory loop (#1704): the kill-switch investigator records a `pending` application for every playbook it injects and nothing ever resolved them, so `times_succeeded` stayed 0 storewide and every `success_score` was a frozen 0.0. Resolves pending → succeeded/failed from PR-merge state + signature non-recurrence, conservatively (success is never credited without evidence), ahead of Sunday's weekly distillation | `sibyl-playbook-resolver.timer` (daily 16:15 UTC) |
| `flip_write_watch.py` | #2427's runner (`sibyl-flip-write-watch.timer`, daily 05:00 America/New_York): pages `flip_write_failed` (critical: the Slack pages channel and an incident) when a domain's streak of failed flip ROUNDS first reaches 2 and on each NEW failure after that, never on a day with no new attempt (`monitoring/flip_write_watch.py`); recovers once on a FULL clear (a PASS newer than the paged failures), pending until the incident side acknowledges it; carries an unresolved page past the lookback; warns on malformed `write_failure` evidence; writes `data/flip_write_watch.json` on every run, a crash included. Exit 0 no streak pages, 42 a streak pages, 1 the watch broke. |
| `price_cache_seam_watch.py` | Alerting wrapper around `audit_price_cache_adjustment.py` — the bare auditor only prints, so the unit runs the wrapper to get the webhook → incident → GitHub-issue path (#1635). Companion repair path: `reingest_ticker_prices.py` + runbook `price_cache_seam_repair.md` | `sibyl-price-cache-seam-audit.timer` (Sun 02:00 UTC) |
| `audit_price_cache_adjustment.py` | The bare auditor: split-vs-crash signature detection over the equity price cache (print-only; wrap with `price_cache_seam_watch.py` for alerting) | manual / via the watch wrapper |
| `secret_value_canary.py` | Provider-agnostic canary that greps a working tree for the actual LIVE values of known env-var credentials (`security/secret_canary.py`), belt-and-suspenders to gitleaks' pattern rules — trusted-context-only (post-merge/self-hosted), never a PR-authored job | post-merge / self-hosted CI (#1464) |
| `audit_docs_coverage.py` | Docs-coverage **ratchet**: a module counts as documented if its basename is mentioned anywhere in its OWN directory's `README.md`/`CLAUDE.md`, or path-qualified (`monitoring/incident_store.py`) in `docs/KEY_CLASSES.md`/`.claude/rules/*.md`. Deliberately mention-anywhere, not row-exact (a rubber-stamp row is worse than none); only dirs that ALREADY have a README are scanned, so it never demands one the threshold convention says shouldn't exist. `--update-baseline` is SHRINK-ONLY unless `--admit-new` | `just audit-docs [--check]`; `--check` runs in `just pre-push` ONLY. CI never runs it (no step in `.github/workflows/`), so a PR pushed without `just pre-push` can merge with it red |

### Crypto v18 density + RV-overlay soak (#1422/#1437)

The crypto-v18 analytic Student-t tail density (`src/sibyl/domains/crypto/density_v18.py`, `V18Density`, flag `SIBYL_CRYPTO_V18_DENSITY`) plus its Phase-C paper-only shadow-proof soak (`src/sibyl/trading/crypto_rv_overlay/`):

| Script | Purpose | Used by |
|--------|---------|---------|
| `fit_crypto_v18_density.py` | Fit per-asset vol-scaled Student-t params (loc/c/nu) from forward log-returns → `models/crypto_v18/{params,metadata}.json` | Phase-A/B fit, manual/gmk |
| `register_crypto_v18.py` | Register `crypto_v18` (analytic tail density, no `dl_expert` tag) as `shadow_production` in the model registry | one-time, post-fit |
| `retire_crypto_v17_cohort.py` | Retire the 5-member v17 DL cohort — strip `dl_expert` tags + deactivate tournament challengers (dry-run default, `--apply`) | one-time, Phase-B |
| `run_crypto_rv_soak.py` | Phase-C shadow-proof soak daemon: score every live crypto scalar-bracket under v18 vs lognormal through the taker rule chain, conservative fills → settlement → append-only JSONL ledger; `--run` daemon, `--score` verdict | `sibyl-crypto-rv-soak.service` |
| `crypto_rv_soak_score_alert.py` | Daily scorer + STOP/GO threshold alerter (#1443): scores the soak ledger, journals the verdict, and Telegram-alerts (freshness-alerter channel) only on a milestone cross (n=100/440/1000) or STOP/GO verdict flip (`last_decision` latch, no spam); silent otherwise, fail-soft | `sibyl-crypto-rv-soak-score.timer` (daily) |

### RSI run-3 null suite (A5-5.2 sweep, #1826)

The 12-shard × 200-rep null-calibration suite behind the A5-5.2 decision. Long-running (~23 h × 12 cores), so it is launched as a **transient** `systemd-run` unit — which is exactly why `scripts/lib/systemd_targets.sh` now skips transient units in the stale-daemon sweep (#1808 relaunched this suite from rep 0). Only the durable entry points are inventoried here; the per-check scripts (`rsi_c1_*.py`, `rsi_c2*.py`, `rsi_c3_freeze_gate.py`, `rsi_base_rate_check.py`, `rsi_build_geometry.py`) are experiment internals.

| Script | Purpose | Used by |
|--------|---------|---------|
| `rsi_canary_null_shard.py` | One shard of the null suite: replays the canary decision path under the null and writes `rsi_canary_null_<s>.{pkl,artifact.pkl}` | launched per-shard by the two drivers below |
| `rsi_run3_launch.sh` | Attempt-3 launch driver (#1796 hardening): `flock` single-instance, geometry ALWAYS rebuilt fresh + sha256'd (sweep §10 — a stale npz is REFUSED, never silently reused), pre-existing shard artifacts refuse the launch, exit 0 requires artifact count == `N_SHARDS`. Shard seeds derive from `(base_seed, world, rep)`, so a crashed shard reruns bit-identically instead of voiding the run | gmk, `systemd-run --user --unit=sibyl-rsi-run3` (needs loginctl lingering) |
| `rsi_run3_replay.sh` | REPLAY-for-persistence driver (protocol §3, `docs/preregistration/2026-08-15-run3-replay-persistence.md`): re-runs all 12 shards bit-identically against attempt 3's OWN geometry — never rebuilds it — into a separate `replay/` dir so attempt-3 files stay read-only. `flock`-guarded; preconditions demand the exact shard index set {0..11} for BOTH artifacts and stdout summaries, not a count of 12. Its header documents a `set -e`/`pipefail` trap family that has now bitten twice: `var=$(ls … \| wc -l)` dies on an empty GLOB, and (#a1b1959, 2026-08-17) `find` on a MISSING directory exits 1 — the pre-existing-pickle scan ran before `mkdir -p`, so every first replay aborted with `status=1/FAILURE` and an empty journal | gmk, after attempt 3 completes clean |
| `rsi_pool_verdict.py` | Adjudicates the pooled verdict across shards; `--verify-against <attempt-dir>` cross-checks a replay against the original run | `rsi_pool_verdict.py <dir> [--verify-against <dir>]` |

### RSI A6/A7 calibration lane (amendments A6 #1928 / A7 #1940, phases through #1957)

The pre-registered calibration-collection → frozen-derivation pipeline. Same
inventory convention as above: durable entry points only; the `a6_*`/`a7_*`
library modules are experiment internals documented in
`src/sibyl/research/README.md`.

| Script | Purpose | Used by |
|--------|---------|---------|
| `rsi_launch_preflight.py` | Verdict-annotation launch preflight (design §7, `docs/superpowers/specs/2026-08-31-verdict-shepherd-design.md`): read-only, fail-open, unconditional — prints `sibyl.monitoring.verdict_shepherd.pending_summary()`'s one-line unadjudicated-RSI-verdict projection so an operator never launches past one blind; any error (corrupt ledger, missing store, even a failed import) prints "verdict annotation unavailable" and exits 0, never a launch blocker | operator, run by hand before `rsi_a7_collect.py`/future launch tooling — NOT imported by the driver itself |
| `rsi_collect_corpus.py` | A6 calibration-collection driver — the launch-precondition template (freeze tripwire, clean-tree allowlist, import-path + import-closure audits, O_EXCL lock, provenance continuity w/ signed supersession, durable `outcome.json`) the A7 driver carries verbatim. Its lineage ended TERMINAL 2026-08-21 (0 passes/3,840) — kept frozen for that record | gmk (historical; sealed lineage at `data/research/rsi_run4/attempt2/`) |
| `rsi_derive_criteria_v2.py` | A6 frozen derivation driver (exit 0 sealed / 2 terminal / 3 extend / 1 structural) | invoked by `rsi_collect_corpus.py` at round boundaries |
| `rsi_a7_collect.py` | A7 launch driver (P-A7-7): A6 preconditions verbatim **plus precondition-0** (pre-launch artifacts must exist AND be gate-green, provenance-bound) and 27-file dependency-closed freeze tables (15 derivation + 12 instrument) verified at every launch AND on every CI build (`TestDriverFreezeTables` — edits to frozen files redden CI until the freeze is re-recorded). §2.6 loop: 3 streams × 16 units × 2 blocks × 20 slots = 1,920 calls/round, min 3 / cap 6 rounds. Exit 0 sealed / 1 structural-or-precondition / 2 terminal / 3 paused / 4 instrument refusal (durable) | gmk, `systemd-run --user --unit=sibyl-a7-collect` (launch = operator checkpoint; command in the A7 freeze record) |
| `rsi_a9_c4.py` | A9/C4 composition-tolerance calibration driver (prereg 2026-09-02 + Amendment 1): 7 fail-closed preconditions, amendment-gated `--workers` parallel generation behind a byte-identity hard gate, exit 0/1/2 (+3/+4 off-contract) |
| `rsi_derive_criteria_a7.py` | A7 frozen derivation driver: verbatim `SCRIPT_CONSTANTS` copy of the operator-signed table (startup equality tripwire, CI-pinned), pinned geometry sha, strict corpus load → `derive_a7` + criteria hook → report + provenance JSON. Exit 0 sealed / 2 terminal / 3 extend / 1 structural | invoked by `rsi_a7_collect.py` at round boundaries; operator-invocable standalone |
| `rsi_a7_prelaunch_artifacts.py` | A7 pre-launch artifact generator (§5.4): certified sweep + prelaunch bundle against the pinned run-3 geometry → `sweep_artifact.json` + `prelaunch_bundle.json` for the freeze record. Exit 0 all gates green / 2 artifacts written but a gate RED (freeze must not complete) / 1 structural. The production sweep is a 10–20 CPU-hour job | gmk, once, before the freeze record |

### Incident digest (P1c.1, #1550)

| Script | Purpose | Used by |
|--------|---------|---------|
| `incident_digest.py` | Oneshot: builds + posts the daily 9am-ET Slack rollup (`monitoring/incident_digest.py`'s `load_snapshot`/`build_digest`) — the compensating surface for `incident_ingress.py`'s transition-gated recurrence branch, which now stays silent between an incident's opening ping and its next severity escalation, and since #1620 also carries the ADR-026 release-clock watchdog (six accrual clocks; passes the repo root explicitly so a stray cwd can't read the wrong tree) | `sibyl-incident-digest.timer` (daily 09:00 America/New_York, `Persistent=true`) |

### Context telemetry (Step 5 of the 2026-09-09 dev-process proposal)

| Script | Purpose | Used by |
|--------|---------|---------|
| `context_telemetry.py` | Weekly harvester that makes the effect of the process fixes OBSERVABLE (every number in `docs/process/2026-09-09-context-proposal/transcript_forensics_12_claims.md` came from one artisanal pass). Per ISO week, from the Claude project-state dir: `active_transcripts` (files with an operator message in the week) + `session_starts` (files whose FIRST operator message is in the week), `operator_prompt_gap_minutes` (table header `op_min`; a LOWER-BOUND INTERACTION PROXY, not attention: the week's operator stamps sorted, consecutive gaps summed, each capped at 30 min and charged to the local day of the EARLIER stamp so a gap across midnight is not lost — `op_min_basis="prompt-gap-30"`, the basis field saying what is measured rather than carrying a retired "engaged" claim; a one-prompt day reads 0; harness `type: user` turns such as `<task-notification>`, `<local-command-stdout>`, `⏺ …`, `isMeta`/`isCompactSummary` are excluded by flag/structure/prefix read from the live transcripts, while typed slash commands and `[Request interrupted` — the operator pressing Esc — count. That prefix list is a DENYLIST, so `harness_turns_excluded` is reported and any COUNTED turn opening like markup is printed on stderr — one line per DISTINCT prefix with an ×N count, capped at 5 with the remainder stated, so a new shape at 500 rows announces itself once instead of becoming the noise the tripwire exists to prevent (`suspect_operator_turns`/`_prefixes` in `--json`)), `compactions` (`compact_boundary` records = memory-eviction events), `unverified_tags` + `unverified_msgs` (tokens vs assistant messages carrying ≥1), `lint_fires`/`lint_flagged` (`citation_lint.log`, PR #2169 H3), `hook_blocks` by predicate family + `overrides` (`hook_blocks.log` H4 — a row is a block only if it carries `outcome: "blocked"`, so crash rows are `hook_errors` and any future row type lands in `hook_rows_unknown` (per week; `hook_rows_unknown_all_time` in `sources` is the whole-log count, deliberately named apart) instead of reading as enforcement; overrides come from Bash commands whose LEADING env assignment is `SIBYL_ACTION_PREDICATES_DISABLE=`, so `echo SIBYL_ACTION_PREDICATES_DISABLE=1` is a mention, not an override. **NO `override_rate` is published**: the numerator is harvested from the transcripts and `hook_blocks` from the hook log — two populations with no join key, so neither is the other's denominator and either can be rotated away on its own), `gmk_fact_probes` (`ssh … gmk` at COMMAND position — quoted regions skipped, so `echo ssh gmk` is not one — ∧ systemctl / `/etc/sibyl/env` / `count_dl_experts` / `alpha_event_ledger`, that fact class matched UNBLANKED because it is the payload of the remote command) beside `oracle_calls` (`sibyl doctor state` at COMMAND position too — quote-blanked, split into simple commands, leading assignments and wrappers stripped, the command token optionally path-qualified (`.venv/bin/sibyl`), so a heredoc or `cat >>` body that merely mentions the command is not a call. The residual is two-sided and stated in `caveats`: a call written inside quotes is still missed, and an unquoted body line that OPENS with the command is still counted) so the probes' fall to 0 is a migration signal, not a false success; `panel_calls` (`panel_review` + `panel_consult` exactly, incl. subagent transcripts found by `rglob` under any `subagents/`), `panel_input_kb` + `panel_out_kb` (the RESULT bytes joined by `tool_use.id` → `tool_result`, following a backgrounded call's task id — keyed `(session_id, task_id)`, since task ids are short and per-session, falling back to the task id ALONE only when exactly one notification in the whole tree carries it (`panel_out_cross_session`; two sessions sharing an id is `panel_out_task_id_ambiguous` and stays unresolved) — to its `<task-notification>`, and `stat`-ing spilled `tool-results/*.txt`; a spill NAMED but missing is unresolved, never the ~300-byte stub's own bytes, and any week with an unresolved call renders `panel_out_kb`/`kb/pr` as `n/a` rather than publishing a lower bound as a number — the partial sum rides `--json` rows as `panel_out_kb_resolved`, never the table), `panel_kb_per_merged_pr` = (in + out) / merged (ONE cached `gh pr list`, query padded one day; a list that hits the 500 cap renders `n/a`, never a short count), `memory_files`/`memory_feedback` (counts NOW, current week's row only) + `memory_new` (files FIRST SEEN per the `<state>/context_telemetry_seen.json` sidecar — no filesystem stamp measures creation: a Claude Code Edit mints a new inode. The cohort already present when the sidecar was created is its own `seed` map and is NEVER counted as new — otherwise a fresh clone reads the whole memory dir as one week's writing — and a week ENDING at or before the sidecar's `seeded_at` day renders `n/a`, not 0, because before the sidecar existed the script observed nothing; a seed run is therefore `n/a` everywhere and `sources` carries `memory_seeded`/`memory_seed_basis`), `agents_spawned`. Records are deduplicated by `uuid` across all files (forks, embedded sidechains), with a content digest per uuid so a same-uuid/different-payload collision is counted (`uuid_conflicts`) rather than resolved silently by file order, and a top-level record whose `sessionId` names another transcript present in the tree is attributed to THAT file, not to whichever name sorted first — and that attribution is VERIFIED against the named owner's own uuid set rather than asserted, so a drop the owner does not carry is reported as an orphan (`foreign_session_verified`/`_orphans`/`_by_path`) instead of vanishing from every column; a naive timestamp is a parse error (counted in `transcript_ts_errors`, separate from JSON failures); a transcript with no classifiable record renders `n/a`. **`n/a` is never `0`**: an absent input, or a week that predates a fires-only log's first row, renders `n/a` (the `Severity.ERROR`-above-`CRITICAL` rule in `doctor/probe.py`). `--append` writes one JSON line per week to `<state>/context_telemetry.jsonl`, idempotent per `(week, tz, subagents, computed_through)` (latest wins). No daemon, no timer, no cron. | `just telemetry` (last 4 weeks) / `just telemetry-append`; `uv run python scripts/context_telemetry.py --since 2026-09-01 --no-gh --json` |

### `scripts/lib/` — sourced shell libraries (not executables)

Sourced with `.` by other scripts; running them directly does nothing. They
exist because the same logic living in two scripts is the defect class this
directory keeps producing — a checker that discovers targets differently from
the actuator verifies a different set and reports green.

| File | Purpose |
|------|---------|
| `systemd_targets.sh` | The ONE systemd discovery + build-verification library, shared by `deploy-local.sh` and `restart_stale_daemons.sh` (it replaced five mutually-inconsistent mechanisms). `sibyl_list_persistent_units` returns **0 = asked (output may be legitimately EMPTY)** vs **2 = COULD NOT ASK** — collapsing those is how a deploy certifies a fleet it never saw. `sibyl_unit_build_sha` reads `/proc/<pid>/environ` and is TOTAL by construction (callers run under `set -euo pipefail`). `sibyl_unit_flattens_on_stop` holds back shared-account options engines whose graceful stop would flatten a sibling's positions. It also skips TRANSIENT (systemd-run) units — they have no installed definition to converge onto, and "restart" re-runs their command from scratch (#1808: the post-merge sweep relaunched the transient `sibyl-rsi-run3.service` null suite from rep 0, destroying ~23 h × 12 cores); an UNREADABLE `Transient` property fails toward SKIPPING, loudly on stderr (a wrongly-skipped daemon converges next sweep; a wrongly-restarted transient loses its compute). |
| `build_stamp.sh` | `sibyl_write_build_provenance` — the ONE writer of `data/deploy/{build.env,build_stamp.json}`, atomic write-then-rename. Both convergence paths call it, so a daemon can never be restarted onto new code while the stamp still claims the previous SHA. |
| `platform.sh` | Cross-platform shims (macOS vs Linux coreutils differences). |
| `telegram_notify.sh` | Shared Telegram sender for alerting scripts. |

### Safety

The wallet scripts (`return_funds_to_ledger.py`, `swap_usdc_to_usdce.py`) default to **dry-run mode** and require explicit `--execute` to perform transactions.
