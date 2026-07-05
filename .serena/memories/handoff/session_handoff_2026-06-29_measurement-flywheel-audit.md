# Session handoff — 2026-06-29 (ADR-021 measurement-first: build + cross-domain flywheel audit)

## What shipped this session (merged + deployed gmk)
ADR-021 measurement-first flywheel, ~18 PRs:
- **Phase 1 scoreboard** (#1115/#1118/#1122/#1124, mig 039-041): `learning/alpha_event_ledger.py` + `monitoring/scoreboard.py` (`ScoreboardSubscriber` → `model_performance_series`: NFL/MLB Brier/IC, crypto event-level RPS). Separates SIGNAL vs EXECUTED.
- **Phase 2 eval harness** (#1125-#1128, mig 042-045, ADVISORY): equities-in-series + lazy challenger reg, paired read, live-settled AND-gate into `promotion_gate.decide()`, operator verdict surface.
- **MLB fan-out + durability** (#1129/#1130/#1131/#1132).
- **Measurement hardening** (#1133-#1138, #1142): re-emit dedup + SQL pushdown, `monitoring/measurement_health.py` invariants (+ stale_open #1138), DSR cumulative_trials→**capped concurrent-active** (#1142 #58, full-panel reversed the #1141 lifetime-family), hermetic flake fix (#1140 #53).
- **#41 equities-ledger** (#1144 date-idem key + gmk data-repair 12544→9218¢; #1147 cost-inclusive basis); **mlb watchdog crash-loop** (#1145 MemoryMax 2G→8G + WatchdogSec 60→180s, ~8.5h outage). Triage: #1083/#1085/#1089/#1091 merged; #1080/#1082/#1141/#1148 closed.
- **docs(sync)** PR #1153 (SESSION_LOG ADR-021 arc + CLAUDE.md stats + KEY_CLASSES `measurement_health`/DSR-cap + monitoring-README row + `.serena/project.yml` stats refresh).

## THE KEY FINDING (cross-domain flywheel audit — live evidence + a full 7-model panel/domain)
**The flywheel GENERATES but cannot MEASURE.** `model_performance_series` has ONE domain — mlb (12 Brier pts). Crypto 513 recorded / **0 settled**; economics absent; equities 0 series rows. ROOT CAUSE (verified to the line): the ledger records the SIGNAL (every watched contract) but `live_trader._settle_expired` (live_trader.py:3056) settles ONLY `pnl_tracker.open_position_ids` (FILLED) → unfilled signal-predictions orphaned → scoreboard measures only the executed subset. Detail: `mem:project_flywheel_audit_2026-06-29` (auto-memory) + `docs/SESSION_LOG.md`.

## NEXT (operator chose: all 3 in order, panel-review each PR)
1. **CRYPTO P0 (in build, worktree `claude/signal-settlement-reconciler`):** a SIGNAL-settlement reconciler OFF the trade path — sweep open ledger rows past expiry → call the EXISTING `_contract_settler` (Kalshi-authoritative by contract_id, already position-independent) → `mark_settled` (already idempotent) + publish a PnL-free `SettlementEvent` so `ScoreboardSubscriber` recomputes. Capped/batched/fail-soft + backfill the 601 crypto/70 mlb orphans. (Panel design converged 6/7; ledger `mark_settled` already has `WHERE settled_at IS NULL`.)
2. **ECONOMICS:** fix `macro=None` pollution (model.py:212 silently emits ~0.5 preds that poison the live Bayesian regime loop) + a lightweight shape-aware calibration log. DON'T build the full scorer (econ settles ~20-30/yr — too sparse; panel unanimous).
3. **EQUITIES:** densify the 252d-forward measurement (→0 series rows for ~a year; add 21/63/126d ladder + per-rebalance hit-rate + the 6-metric gate as a time series) + fix the challenger-registration BUG (#963-965 "closed loop" never registers a `ModelEntry` → auto_promote hard-fails). LEAVE actuation (hardcoded equities_v7 pin) gated per ADR-021.

## Standing constraints / gotchas
- Operator: "slower to action, higher conviction"; panel-review each PR; **when you fire the panel, all 7** (`mem:feedback_panel_all_seven_not_subset` auto-mem) — OpenAI key is quota-exceeded (errors on every panel; top up).
- Live-order/actuation path stays gated (ADR-021); these fixes are measurement/correctness only.
- Parallel sessions this day: weather CRPS (#1137/#1139/#1146), dx-paper Python executor (#1149/#1150 + ADR-022), measurement-health coverage funnel (#1151), derivatives→flywheel roadmap. They concurrently write MEMORY.md — watch for contention.
- gmk: `sibyl-paper-mlb` now 8G/180s; #41 ledger repaired; verify daemon health after deploys.
