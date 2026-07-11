# Session handoff 2026-06-28 — ADR-021 Phase 0/1: the measurement scoreboard

A flywheel audit + 7-model panel found the ADR-005 "autonomous learning flywheel" earns **$0 by construction** — and the root cause is deeper than the known actuation gap (the auto-promoted `shadow_production` label has no live-order consumer): **there was no way to measure whether a model actually improves.** `SettlementEvent` carries no model identity and `PerModelTracker` buckets by domain not model, so a per-`(model, version)` rolling quality series was structurally impossible. This session re-labeled the framing (Phase 0), deactivated cruft + fail-closed the gates masking the gap, and built the measurement keystone (Phase 1). 16 PRs merged to main; gmk recovered + deployed.

## Phase 0 — deactivate / honest re-labeling (merged)
- **#1107** — honest re-labeling (docs-only): new `docs/adr/021-measurement-first-flywheel.md`; CLAUDE.md Overview + Strategic Direction re-labeled; ADR-005 gets an append-only framing-correction banner; ADR README index gains 019/020/021 rows. Downgrades the *claim*, not the *capability*.
- **#1108** — alpha-decay self-monitor restored.
- **#1109** — Hermes procedural-memory arm quarantined (deactivated, NOT deleted — `playbook_store`/`playbook_synthesis` etc.).
- **#1110** — LLM free-association synthesizer leg demoted.
- **#1111** — tournament promote mis-key fixed (now shadow-gated).
- **#1112 + #1116** — fabricated `psi=0.31` constant → real `drift_confirmed` signal.
- **#1113 + #1117** — DSR/overfitting (PBO) gate fail-closed (+ crypto).
- **#1114** — dashboard drawdown display clamp.

## Phase 1 — the measurement keystone (merged)
- **PR-1 #1115 — provenance + ledger foundation.** Migration **039** (`alpha_event_ledger` + `model_performance_series`). `learning/alpha_event_ledger.py`:
  - `AlphaEventLedger` — two-phase PG write. `record_prediction(signal, …)` inserts one immutable open row per prediction at decision time, INCLUDING gate-rejected/unfilled WATCH/HOLD names (measures the MODEL, not the executor — 99% of scored names never fill). `mark_settled(event, …)` / `on_settlement` back-fills on resolve, matched by `prediction_id` else natural key, computes `realized_pnl_cents = gross − cost` + `time_to_resolution_hours`.
  - Correctness invariants (ADR-021 §5): replay-deduped on `(prediction_id, contract_id, settled_at)` (the 11x-economics gotcha); drops `is_backtest` on settle (backtest-pollution gate) but TAGS it on record; NULL `cost_cents` = explicit gross flag, never cast to 0 (the crypto +78% zero-fee incident); fail-soft everywhere; health counters `skipped_missing_identity`/`unmatched_settlements`.
  - `mint_signal_provenance(signal, …)` / `feature_set_id(model_dir)` — stamp `prediction_id` (uuid4) + `feature_set_id` (sha256 of feature schema) + model identity onto `Signal.metadata`; idempotent on re-stamp.
- **PR-2 #1118 — NFL binary scoreboard.** `monitoring/scoreboard.py`:
  - `ScoreboardSubscriber` — settlement-bus subscriber; reads back-filled ledger rows for the settling `(model_id, model_version, domain)` over a rolling window, persists a series point to `model_performance_series` (PG SoT), mirrors the headline to `data/<domain>/rolling_ic.jsonl` in the EXACT shape `/api/portal/rolling-ic` parses → NFL panel flips `not_tracked`→live with ZERO portal code change.
  - `compute_scoreboard` (pure) — SEPARATE cohorts: **signal** (Brier/log-loss/ECE over all settled incl. side-less; rank-IC/hit over `side_known` subset) measures the model; **executed** (realized gross over known-basis fills, NET only over cost-known) measures execution. Bootstrap CIs. `ScoreboardConfig` (window_days=365), `ScoreboardResult`, `CohortMetrics`.
- **PR-3a #1122 — crypto event-level RPS.** Migration **040** (rps + bracket-geometry columns). `compute_scalar_bracket_scoreboard` / `ScalarBracketResult` score a scalar-bracket (mutually-exclusive ORDERED partition) by mean per-event **Ranked Probability Score** (lower-is-better; rewards mass NEAR the realized bracket — what per-bracket Brier can't see). Pipeline: group by event → dedup to EARLIEST `predicted_at` (decision-time, not latest scan) → completeness gate (every bracket settled, M≥2, exactly one YES; incomplete/void counted-not-scored) → order by price → per-event RPS + top-1 hit vs `1/M` baseline → aggregate with CI bootstrapped OVER EVENTS (bracket rows aren't independent). RPS primitives in `scoreboard_metrics.py`: `ranked_probability_score`/`top1_hit`/`bootstrap_mean_ci`. `record_prediction` ungated to `{nfl,crypto}` with bracket-geometry/horizon/regime stamping in `live_trader.py`; portal renders RPS lower-is-better.

## Follow-ups (merged)
- **#1119** — `deploy-local.sh` rebuilds OCaml on deploy (root cause of a stale dx-kernel binary).
- **#1120** — economics clips housing/permits YoY + logs the RoBERTa fallback.
- **#1121** — `paper-ledger-soak` tolerates foreign-schema ledgers.

## gmk recovery + deploy
Full recovery: expired git token un-frozen → swapped to a **read-only SSH deploy key** for durable pulls; dx-kernel **dune-rebuilt**; migrations **039+040 applied**; crypto+NFL daemons + dashboard restarted on the new code; scoreboard subscribers **log-confirmed wired**. Crypto RPS data populates over hours (scan→settle); NFL is idle (offseason).

## Panel sign-off + state
Phase 1 done **AS INFRASTRUCTURE**; live-point validation is a 24–48h acceptance gate (NFL offseason ⇒ crypto RPS is the near-term live signal). **P0.5/PR-4 (equities into the series) re-sequenced to BEFORE Phase 2.** Three hardening items are Phase-2 entry criteria.

## Open follow-ups
- **#44** — scalar-bracket void-handling / void-bias (incomplete partitions are counted-not-scored today; ensure no systematic bias).
- **PR-3b** — weather into the scalar-bracket scoreboard (once its ladder geometry is stamped onto the ledger; `scalar_bracket_domains` currently crypto-only).
- **PR-4 / P0.5** — equities into the series (it stays served by `festina_composite_stats` today to avoid a double-write; re-sequenced ahead of Phase 2).
- **#47** — Phase-2 entry criteria: series-access idempotency, provenance integrity, void-bias.
- **#41** — 252d drift consideration.
- **#43** — live dashboard check (verify the `/api/portal/rolling-ic` NFL panel + crypto RPS render live once data populates).

## Gotchas / lessons
- The whole point of the two cohorts: a model can have a great Brier and a terrible realized return — `compute_scoreboard` surfaces SIGNAL (the model, every scored name) vs EXECUTED (the fills only) separately; never conflate them.
- A NULL `cost_cents` is the explicit "un-costed / gross" flag — NEVER cast it to 0 (gross-as-net is the crypto +78% incident).
- Scalar-bracket CIs MUST bootstrap over EVENTS, not bracket rows (a partition's brackets are negatively correlated, not independent).
- `record_prediction` fires every scan ⇒ dedup to the EARLIEST `predicted_at` per bracket (the decision the position was opened on).
- All measurement is fail-soft and OFF the settle path — a scoreboard/ledger write failure must never break a settlement.
