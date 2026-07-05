# Session handoff — 2026-07-04/05 (fast-domain flywheel Phase 0+1: options sleeves + in-process shadow forecaster)

## What shipped this session (merged + deployed to gmk, live-verified)

**Phase 0 — per-strategy options sleeve-NAV attribution (#1199, #1201).** New package `src/sibyl/trading/sleeves/` (`OptionsSleeveLedger`/`SleeveState` replay the strategy-tagged `data/options_trades.jsonl` into per-strategy cash+position state, integer cents, convention-free NAV mirroring `festina/sleeve_nav.py`'s argument; `mark_sleeve`/`nav_cents`; `returns_writer.py` appends daily NAV → JSONL; `scoring.py::score_sleeve`/`persist_sleeve_point` feed `model_performance_series` domain "options"). New `scripts/write_options_sleeve_returns.py` + `sibyl-options-sleeves.{service,timer}`. New shared `src/sibyl/execution/options_trade_log.py::append_trade_log_entry` writer, called from both the order-response proxy AND `FillTracker`'s terminal-fill path (#1201) — closes the "partial→filled" cumulative-booking gap.

**Phase 1 — in-process shadow forecaster closes the crypto promotion→order-path transmission gap (#1202, #1203).** `src/sibyl/execution/shadow_forecaster.py::ShadowForecaster` (panel-reviewed "ADR-023" Option B — standalone shadow-trading service rejected as a category error) runs a domain's `shadow_production` model on production's OWN tick/context, record-only, fail-soft, under the shadow's own `(model_id, model_version, model_dir)` identity via a DIRECT `record_prediction` call. `execution/crypto_bracket_fields.py` lifts shared bracket-geometry helpers out of `live_trader.py` so production + shadow stamp identical fields. Seam hooks (`set_shadow_forecaster`) wired into `trading/directional.py`/`hybrid.py` + config `[trader.shadow_predictor]`. New `monitoring/scoreboard_pairs.py::crypto_paired_comparison_ledger` — ledger-backed paired comparator keyed on the FULL `(model_id, model_version)` tuple (vs the pre-existing JSONL-backed `_crypto_paired_comparison`'s model_id-only key), event-level RPS over the alpha-ledger rows the shadow forecaster populates with perfect same-tick pairing.

**DEPLOYED to gmk + LIVE-VERIFIED** (not just CI-green): shadow identity `crypto_20260704_1900` is accruing paired rows against production `crypto_v16b` on the real gmk book.

**The catch that made "deployed" mean something (#1203).** Live gmk verification found the crypto paper book runs `SignalEnsembleStrategy`, not a bare `DirectionalStrategy` — `LiveTrader.set_shadow_forecaster`'s `hasattr` gate saw an ensemble with no forwarding hook and skipped SILENTLY, so zero shadow rows accrued despite the wiring looking complete in code review. Fixed same-day: `SignalEnsembleStrategy.set_shadow_forecaster` forwards to every child that accepts one, per-child try/except isolation (panel-unanimous — one child's failure can't starve its siblings), loud warning when no child accepts it, sibling-starvation regression test.

## NOT done — do not treat as shipped
- **Gate-wiring PR #1205** ("crypto live-confirmation confirms on the shadow forecaster's ledger") is **OPEN, in review, NOT merged**. `crypto_paired_comparison_ledger` exists and is exercised on gmk, but `live_confirmation`'s mandatory promotion gate does not yet read it. Don't document or assume this is closed until #1205 merges.
- No formal ADR doc exists yet for "ADR-023" — it's referenced in code/plan docs (`docs/superpowers/plans/2026-07-04-phase{0,1}-*.md`) but has no `docs/adr/023-*.md` file. Worth writing up formally in a future session.

## Process notes worth repeating
- **SDD (spec → tasks → panel review at each task boundary) held for both phases** — no rework once code review started. Both phases had a written plan doc under `docs/superpowers/plans/` before implementation.
- **Verify against LIVE state, not CI green** (recurring lesson, reconfirmed hard this session): the ensemble-forwarding gap was invisible to every unit test (they construct `DirectionalStrategy` directly, never the ensemble wrapper the real crypto book runs) and only surfaced as "zero shadow rows" against the real gmk deployment. A green test suite said nothing about whether the seam actually fired in production.
- A `hasattr`-gated forward seam is only as complete as its LEAF coverage — any future wrapper strategy (a new meta-strategy, another ensemble variant) needs its OWN explicit forward, not just inheriting the gate's silence-on-absence default.

## Doc-sync (this PR)
Ran the repo-tracked-docs `/sync` layers in a fresh worktree (`claude/doc-sync-2026-07-05`): `just stats-fix` (1172→1179 Python src, 430→432 deploy units, 49→50 migrations), CLAUDE.md Module Map (`trading/sleeves/` row + `execution/`/`monitoring/` extensions + Strategic Direction ADR-023 bullet), `docs/KEY_CLASSES.md` new section, `docs/SESSION_LOG.md` new entry, this handoff + `core/project_overview.md` refresh.

## Standing constraints / gotchas (carried forward)
- Live-order/actuation path stays gated (ADR-021/ADR-005) — Phase 0+1 are measurement-only, no order-path change.
- Operator: "slower to action, higher conviction"; panel-review each PR; when you fire the panel, all 7 (`mem:feedback_panel_all_seven_not_subset`).
- Primary checkout `~/rice/sibyl` is git-read-only and goes STALE — always read/work in a fresh worktree off `origin/main`.
- gmk: verify daemon health after any deploy (persistent daemons import `sibyl` once at startup — a bare `git pull` leaves them stale; use the post-merge hook or `scripts/restart_stale_daemons.sh`).
