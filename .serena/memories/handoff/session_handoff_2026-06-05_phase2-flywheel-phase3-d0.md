# Session handoff — 2026-06-05/06 — WS-FLY Phase 2 + Phase 3 D0 hedging SHIPPED + Phase 4 gates

**STATUS (2026-06-06): ALL session PRs MERGED to main** — #793–#807 (Phase 2 flywheel, Phase 3 D0
hedging substrate + integration, Greeks-stress gate, settlement wiring, stacker reason). origin/main
tip ≈ a4ffe8a8+. Money = integer cents. Paper-first. ADR-005 promote asymmetry preserved.

**Phase 4 executed on gmk (no bypass flags — gates correctly HOLD):** `crypto_tft_v17` retrained (5th
DL expert; trained on CPU — the Phoenix3 iGPU's ROCm matmul probe fails) → `count_dl_experts` 4→5;
`settlement_stats_from_events` (#805, deployed+verified) flips §5 settlement to real 281/5 → ADR-005 §5
PASSES. Crypto cohort settled (108) + tournament-scored; deep-hedger NN trained (BTC). Both deeper gates
now EVALUATE + correctly hold: stacker `insufficient_rounds` (1 round; needs 2nd weekly to compute
mean_ic — that's the `aggregate_rounds` <2-rule, NOT a bug), deep-hedger `below_eval_margin` (NN −9.8%
CVaR vs analytical). **To actually promote: the cohort/NN must BEAT their baselines (more training/data
/weekly rounds), not flag-flips.** D3/D4 remain gated.

**Next forward work (none blocking):** Phase 5 (ADR-014 options-market-taking analysis — a doc, draftable
locally); a 2nd crypto weekly tournament round (natural accrual) to let the stacker compute mean_ic; deep-
hedger NN tuning to beat analytical CVaR; wiring #800's broker port to a live options client (D2).

**Phase 3 D0 status: COMPLETE end-to-end on paper.** #796–#800 merged; **#801 (OPEN)** wires items
1–4: schema_versions registration, OCaml `Bridge.write_option_intent` (brain half),
`EquityIndexBetaHedge` book entry, and `option_intent_ports.py` (executor ports ← KillSwitch +
MultiLegOptionLimitChecker + book spot + dry-run broker). End-to-end test: OptionExecutionEngine
through real KillSwitch + multi-leg + book. `just pre-push` green (1857 tests + OCaml).
**Design call recorded:** option execution intents do NOT route through RiskManager.check_signal's
prediction layers (CVaR/drift/feature-health assume model_prob/edge) — applicable gates are
KillSwitch + multi-leg net-Greeks; TTL/stale-spot/idempotency in the engine.
**Next (D1):** replace dry_run_broker_submit with a live options client; drive hedge_signal_from_book
on a schedule; OCaml-side intent emission from the deep hedger. D3/D4 gated on Phase 4 (≥5 DL experts).

## What shipped this session (8+ PRs, none merged)

| PR | Branch / worktree | Workstream |
|----|-------------------|-----------|
| #793 | `claude/phase2-flywheel-2026-06-05` @ `../sibyl-phase2-flywheel` | WS-FLY FLY-1a/1b + FLY-2 |
| #794 | `claude/phase2-roll-2026-06-05` @ `../sibyl-phase2-flywheel-phase2-roll` | WS-FLY FLY-3 |
| #795 | `claude/phase2-orchestrator-2026-06-05` @ `../sibyl-phase2-orchestrator` | WS-FLY FLY-4 |
| #796 | `claude/phase3-d0-bookstate-2026-06-05` @ `../sibyl-phase3-d0` | Phase 3 D0 substrate (book_state + fault gate + ADR-012 addendum) |
| #797 | `claude/phase3-d0-bookseed-2026-06-05` @ `../sibyl-phase3-seed` (base #796) | Phase 3 D0 synthetic companion-opener seed |
| #798 | `claude/phase3-d0-optionintent-2026-06-05` @ `../sibyl-phase3-intent` (base main) | Phase 3 D0 OptionIntent/OptionAck wire contract (byte-for-byte xlang parity) |
| #799 | `claude/phase3-d0-multileg-2026-06-05` @ `../sibyl-phase3-multileg` (base #796) | Phase 3 D0 MultiLegOptionLimitChecker (net-Greeks cap per leg_group_id) |
| #800 | `claude/phase3-d0-optexec-2026-06-05` @ `../sibyl-phase3-optexec` (base #798) | Phase 3 D0 **OptionExecutionEngine** (Intent-Ack consumer: idempotency/TTL/stale-spot/risk, injected ports) |

**PR stack shape:** main → #796 → {#797, #799}; main → #798 → OptionExecutionEngine.
The executor depends only on #798 (OptionIntent) at import time; risk/spot/broker are INJECTED ports
(so it stacks cleanly on #798 and is stub-tested), wiring to #796/#799/RiskManager is a later step.

### Phase 2 (WS-FLY continuous-strategy flywheel) — COMPLETE
- **#793 FLY-1/2**: `StrategyTournament` (PSR = deflated Sharpe, Bailey & López de Prado 2014;
  hedgers scored separately on CVaR-reduction-vs-baseline) in `research/strategy_tournament.py`;
  futures+commodity registered in `research/tournament_registry.py`; `MtmAnomalySubscriber` on the
  **separate** SettlementBus MTM channel (own threshold `MTM_DRAWDOWN_THRESHOLD_CENTS`, own ticket
  budget — never inherits binary-domain settlement thresholds); MTM producer (`learning/mtm_producer.py`)
  + `scripts/run_mtm_settle.py` + `deploy/systemd/sibyl-mtm-settle.{service,timer}`; ADR-015
  (`docs/adr/015-continuous-strategy-flywheel.md`). **E2E integration test PASSES**
  (MTM→anomaly→ticket→tournament→promote + binary-gates-don't-fire-on-jitter).
- **#794 FLY-3**: atomic calendar-roll `trading/futures/paired_executor.py` (close-near→open-far,
  metadata execution_style='roll' structural bypass, pair_id) + guarded `LiveTrader._check_rolls`
  (inert until a RollScheduler is injected).
- **#795 FLY-4**: ADDITIVE N-book sleeves — `SleeveConfig`(vol_target/floor/ceil) +
  `default_sleeve_configs()` + water-filling floor/ceil in `_book_default_weights_normalized`
  (empty `sleeve_configs` ⇒ byte-identical to live 2-book path). Per-sleeve PnL attribution
  (`PnLAttributor.summarize_by_sleeve` + `TradeAttribution.sleeve`) + `GET /api/portal/pnl/by-sleeve`
  (declared in `docs/api/portal_openapi.yaml`, drift gate 117=117). **Key call:** did NOT do the
  breaking `allocate_book_split→allocate_sleeves` refactor — allocate_book_split was already
  N-tuple-capable; only `_apply_book_bias` is eq↔fut-specific (no-ops gracefully for others).

**Phase 2 remaining = NON-BLOCKING follow-ons only** (verified by 5-agent audit, workflow wbm84zyw8):
(g.2) 5 dashboard PAGES (futures equity-vs-commodity split, /portal/options, hedger P&L,
Greeks-correlation, continuous-strategy leaderboard) — API half shipped, HTML pages MISSING;
(h) AllocationRecommender (read-only CapitalReallocationTip, no execution) — MISSING. Neither gates
Phase 3.

### Phase 3 (WS-D "go MAX on hedging") — D0 substrate opened (#796)
**The blocker was #787 position-seeding** — hedgers are no-ops because they have nothing to hedge
(book-state problem, not weights). Resolved + shipped:
- **ADR-012 addendum** (`docs/adr/012-deep-hedger-unfreeze-addendum.md`): position to hedge comes from
  a **companion option-opener sharing ONE paper account+checkpoint** with the hedger, as **two
  order-intents sharing a `leg_group_id`** (synthetic seed D0, real fills D1+). Hedger autonomy
  bifurcation: gate metric = **cost-of-protection NOT Sharpe/IC**; analytical hedgers rebalance
  autonomously behind a friction guard, capital stays operator-gated.
- **`src/sibyl/ipc/book_state.py`** — canonical Book Manager (one writer of
  `/tmp/sibyl-dx/book/state.v1.json`, atomic tmp+rename, monotonic sequence, `BookReader.read_checked`
  alarms `SequenceGapError` on gap/rewind, resilient `read()`, `is_stale`, **Greeks derived on read**
  via `net_greeks_by_leg_group(state, pricer)` grouped by leg_group_id — book stores NO Greeks,
  integer cents, versioned). Mirrors DXBridge security (0700/symlink/owner). Pure, UN-WIRED.
- **`tests/unit/ipc/test_book_state.py`** — the **D0 GATE** (33 tests): stale-file,
  partial-write/rename-crash, sequence-gap, read-during-rename race + Greeks/invariants/security.
  `just pre-push` fully green.

## Phase 3 D0/D1 sequence — progress
1. ✅ `src/sibyl/ipc/book_seed.py` — synthetic companion-opener seed (D0 producer) — **#797**.
2. ✅ **OptionIntent/OptionAck wire contract** (message.py + message.ml + byte-for-byte xlang parity
   test) — closes `OptionsSignal`≠`MLSignal` drift. **atdgen NOT in repo** → hand-mirrored
   pydantic+ppx_yojson_conv pinned by a shared golden. **#798**. (NOTE: `FuturesNotionalLimit` from
   Phase-1 §1e was NEVER actually implemented — #792 was MESM26-only; don't cite it as a pattern.)
3. ✅ **`MultiLegOptionLimitChecker`** (cap NET delta/gamma/vega per leg_group_id via
   `net_greeks_by_leg_group`; standalone, not yet wired into RiskManager) — **#799**.
4. ✅ **`OptionExecutionEngine`** (Intent-Ack consumer) — reads `order_intent_<uuid>.json` (#798
   schema), idempotency (InMemory + SqliteIdempotencyStore) + TTL + stale-spot abort + INJECTED
   risk_check, limit@mid never market, partial-fill surfaced not-clean, never-silent acks, atomic
   `process_pending` file IPC. Injected ports (risk/spot/broker) → stub-tested, no hard dep on
   #796/#799. **#800** (base #798). — 19 tests.
5. **NEXT (integration, not new components)**: (a) register `option_intent`/`option_ack` in
   `schema_versions.{py,ml}`; (b) wire #800's injected ports → RiskManager.check_signal + #799
   MultiLegOptionLimitChecker + book_state spot + a TradeExecutor; (c) the **OCaml writer side** —
   OCaml emits `order_intent_<id>.json` (the brain half; uses #798's `yojson_of_option_intent`).
6. **D1**: wire `EquityIndexBetaHedge` (`trading/futures/equity_index_beta_hedge.py` — NO production
   caller today) to read the canonical book. Refresh stale option legs in 3 hedger configs
   (BTC/ETH-28MAR26, SPY250620 — pinned, expire ~MAR26).
7. **D3/D4 gated on Phase 4** (≥5 DL experts — count UNVERIFIED on gmk pg registry; run
   `count_dl_experts()` first).
- **D3/D4 gated on Phase 4** (≥5 DL experts — count currently believed 0, UNVERIFIED on gmk registry;
  run `count_dl_experts()` against `SIBYL_REGISTRY_BACKEND=pg` first).

## Gotchas reconfirmed this session
- Fresh worktree `.venv` is bare → `unset VIRTUAL_ENV && uv sync --extra dev` then
  `.venv/bin/python -m pytest` (first `uv run pytest` leaks parent env / stale sibyl).
- `pytest_changed.sh` maps `src/sibyl/trading/**`→whole `tests/unit/trading/**`, sweeping in
  `test_dx_kernel.py` (OCaml warm-socket daemon needs built binary → fails serially in a fresh
  worktree; NOT a real failure, fails identically on base). #796 touched `ipc/` so its scope was clean.
- Commit from worktree via `git -C <wt> commit` (pretool guard reads shell cwd=main, blocks bare git).
- `just pre-push` runs OCaml dune build+test locally (dune installed) — green.
- New portal endpoint ⇒ MUST add to `docs/api/portal_openapi.yaml` or `check_portal_api_drift.py
  --strict-added` fails.
