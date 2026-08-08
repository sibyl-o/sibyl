# Research

Tracks ML research/enhancement items, discovers new sources (arXiv, web, SEC
EDGAR), and runs the autonomous learning flywheel: anomaly → research-queue ticket
→ challenger tournament → leaderboard. Also hosts SEC-filing analysis and a
file-backed RAG index over Sibyl's decision history.

## Components

| Module | Purpose |
|--------|---------|
| `registry.py` | `ResearchRegistry` + `ResearchEntry` — the research-item store (JSON or PG, same `SIBYL_REGISTRY_BACKEND` selection as `models.registry`). |
| `scout.py` | `ResearchScout` — scans configured sources (ArXiv/Reddit/web) on a schedule, emits a pending-items file for human review (does not auto-ingest). `SourceConfig` / `ScoutResult`. |
| `queue.py` | `ResearchQueue` + `Ticket` — PG-backed (`research_queue`, migration 008) work queue. Producers drop tickets, workers claim via `SELECT ... FOR UPDATE SKIP LOCKED`. PG-only, no JSON fallback. |
| `tournament.py` | Equity challenger tournament — N variants compete on weekly walk-forward IC + DSR + cohort stats; drains `TOURNAMENT_RUN` tickets and writes a leaderboard. `ChallengerSpec` carries `feature_subset` (score-time ablation) and `feature_additions` (train-on-demand). |
| `tournament_registry.py` | Domain → `Tournament` instance + scorer lookup (`get_tournament` / `get_scorer`) so round/rank scripts stay domain-agnostic. The equities scorer does slice-2/3 **`feature_additions` train-on-demand**: it trains a cheap differentiated variant into `models/<challenger>/` (via `equities/challenger_trainer.py`) so an additions challenger scores on merit instead of the byte-identical parent. Fail-soft — an addition the extractor can't materialize (the slice-3 catalog guard) scores the parent baseline. Emission-time validation grounds proposals in `equities/feature_catalog.py`. |
| `backtest_gate.py` | ADR-021 promotion-to-SHADOW **entry gate** (stats core, #1165). Rules on the per-fold **Δ-IC vs the FROZEN incumbent** (the pipeline's common-mode look-ahead cancels in the difference), significance = one-sided **effective-sample lower bound** on the Δ-IC series (a permutation null would cancel the incumbent → wrong hypothesis), overlapping folds de-inflated via `effective_n_folds`, campaign BH-FDR. Pure/DB-free/no-scipy. |
| `gate_eval.py` | The slow I/O half of the entry gate (#1165). Per overlapping fold, trains an **E0-embargoed** (`data_end_date=fold_as_of`) challenger variant + scores it AND the frozen incumbent on the SAME fold → the Δ-IC series `backtest_gate` scores. Fail-closed per fold; injectable train/score seams. Wired into `tournament.auto_promote_eligible(..., backtest_gate=True)` (opt-in; the equities cron sets it). |
| `binary_gate.py` | The crypto ENTRY gate (#1174): reuses the `backtest_gate` stats core over pre-logged `validator_outcomes.jsonl` Brier-skill (higher-better like rank-IC — no sign flip; leakage-safe by construction, no fold training). Folds have NO forward offset (window outcomes are already settled). Dispatched per-ontology in `tournament._backtest_gate_confirms` (equities→`gate_eval`, crypto→this). |
| `digest.py` | Parse/convert/dedupe structured markdown digests into `ResearchEntry` dicts for the ingest workflow. |
| `digest_renderer.py` | Render the daily research-loop digest (ticket counts, outcomes, leaderboard, shadow/prod status) as Telegram-ready Markdown. Read-only. |
| `service_failure_digest.py` | Enqueue one `OPS_TICKET` per failing/stuck Sibyl systemd unit (idempotent by unit name). |
| `explain_consumer.py` | Consumes `EXPLAIN` tickets — root-causes settlement losses / regime changes with lessons-LanceDB context via Claude. |
| `promote_consumer.py` | Applies confirmed PROMOTE chat-actions to the model registry (`registry.promote()`); DENIED actions ack with no change. |
| `sec_scout.py` | `SECScout` nightly orchestrator (primary 23:00 ET pass + 04:00 ET catch-up) over the EDGAR watchlist. |
| `edgar_client.py` | Rate-limited (10 req/s) SEC EDGAR HTTP client with the required `User-Agent`. `EdgarClient` / `TokenBucketRateLimiter`. |
| `filing_parser.py` | Extract structured text from 8-K / 10-K / 10-Q / 13D / 13G / Form 4 filings. |
| `lazy_prices.py` | Lazy Prices alpha (Cohen-Malloy-Nguyen 2018) — text-divergence score over Risk Factors + MD&A across consecutive filings. |
| `rag_corpus_builder.py` | Build the cross-domain RAG corpus from the registry, git log, audit trail, and weekly LLM letters (tolerant of missing sources). |
| `rag_index.py` | File-backed semantic search index (Ollama `nomic-embed-text` embeddings, pickle storage) over Sibyl decision history. |
| `photo_intake.py` | OCR a photographed printout/whiteboard/chart and drop a HYPOTHESIS ticket or save extracted markdown. |
| `rsi_power.py` | Sizes the v1.1 two-arm experiment **before** it runs (pre-registration §10, amendment A2 D6/D7). Pure simulation over synthetic trajectories — nothing here can touch the experiment it sizes. The experimental unit is the **trajectory pair**, not the block and not the event: feedback is assigned once per trajectory, so treating twelve blocks as replicates is pseudoreplication. Inference is a sign-flip randomization over pairs (`sign_flip_p`), whose minimum achievable p-value is `2^-K` — a combinatorial bound, which is how `min_achievable_p` established that the design as written (**K=1**: one adaptive trajectory vs one frozen) could never have returned p below **0.5** at any effect size. Frozen replacement is K=12 pairs × H=12 blocks (power 0.86 at +12pp, FPR 0.003) — scored under the protocol's OWN rule: two-sided alpha=0.05 spent by O'Brien-Fleming over two looks, with an **intersection-union** conjunction, because the claim is "A rises AND dominates F" and a dominance-only test is satisfied by both arms declining with A declining more slowly. K rose from 8 after a panel caught the simulation testing one-sided at 0.05 — a bar twice as permissive as the protocol's own, which also moved the reachability floor from K=5 to K=6. `delta_min_from_nulls` is the pre-registered δ_min calibration rule: `max(0.005 nats, P₉₅ of null-world I)` — the null world may only RAISE the bar, never lower it, because a rule that could lower it would let a noisy pipeline argue itself an easier test. |
| `voice_intake.py` | Transcribe + classify a Telegram voice note (one `claude --print` call) and dispatch the matching research-queue ticket. |
| `browser_scrapers/` | Auto-loaded browser-based source scrapers (`base.py` ABC + e.g. `sec_8k_recent.py`). |
| `rsi_controls.py` | The three anti-Goodhart controls for the v1.1 RSI kernel (pre-registration `docs/preregistration/2026-08-07-rsi-kernel-v1.1.md` §5). Pure — no I/O, no DB, no clock — because these functions decide what counts as *evidence* and must be reproducible from their inputs alone. (1) `holdout_arm()` assigns each event to the generator's world or the gate's, deterministically via salted BLAKE2b: **stable** (an event's arm never changes, so nothing can be re-scored into a friendlier partition), **reproducible** (a skeptic recomputes the whole split and checks the holdout wasn't chosen after seeing outcomes), and salt-versioned — re-salting is a NEW pre-registration, never an amendment, because it silently converts held-out evidence into training evidence. (2) `incremental_information()` scores what a challenger adds *on top of* the market rather than *versus* it: the baseline is the best convex blend `λ·market + (1−λ)·challenger`, so an imitator drives `λ*→1` and earns 0 **by construction** rather than by a remembered threshold — and a challenger that is informative but *miscalibrated* (raw log score worse than the market) is still credited, which a raw challenger-vs-market difference silently zeroes. (3) `shuffled_outcomes()` / `efficient_market_probs()` build the two null worlds — destroyed labels, and a truth-plus-noise market — where a healthy gate must promote ~nothing; a promotion there invalidates the gate and blocks reporting the main result. |

## Notes

- `registry.py` follows `models.registry`'s `SIBYL_REGISTRY_BACKEND` (json/pg)
  selection; `queue.py` is intentionally PG-only (operational state).
- Tournament promotion eligibility (IC > v7 + 0.01 sustained ≥4 weeks, PBO < 0.10,
  adversarial AUC < 0.65, human `/promote` sign-off) is evaluated in the calling
  routine, not in `tournament.py` itself.
