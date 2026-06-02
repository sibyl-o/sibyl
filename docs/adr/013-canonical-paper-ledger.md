# ADR-013: Canonical Paper-Trading Ledger (Event-Sourced Money)

**Date:** 2026-05-30
**Status:** Proposed
**Renumbered:** 2026-06-02 — was filed as ADR-009, renumbered to ADR-013 to resolve a number collision with [ADR-009: Cross-Language Differential Testing](009-xlang-differential-testing.md) (same date; that one is Accepted and depended on by ADR-007/ADR-010). Historical references to "ADR-009" for the paper-ledger work point here.
**Builds on:** audit `docs/audits/2026-05-30-paper-pnl-source-of-truth.md`; PR #501 (display-bug fixes + accounting invariant)
**Supersedes (intent):** the de-facto status of `data/paper_<domain>_state.json` as an *independent* ledger

## Context

The 2026-05-30 P&L audit found that paper-trading money is tracked by **≥10 independent stores**, each accumulating its own running total off the same events, with **no reconciler that asserts they agree**:

| # | Store | Medium | Status |
|---|---|---|---|
| A | `PaperMarketClient._balance_cents`/`_positions` | in-memory | discarded + reseeded every restart |
| B | `PnLTracker` (`_cash_cents`/`_realized`/`_unrealized`) | in-mem → JSON | **de-facto master** |
| C | `positions_ledger` (PG) | postgres | 10-min-stale projection, no PnL column |
| D | `paper_trading_*` PG tables (migration 003) | postgres | **orphaned** — never written by `src/` |
| E | `festina_shadow_pnl` (+ phantom `festina_shadow_equity`) | postgres | separate equities book |
| F | `PerModelTracker` realized tally | JSON | double-counted on restart (fixed PR #501 HIGH-2) |
| G | `copy_pnl_state.json` | JSON | separate `copy_cli` loop |
| H | `MarkToMarketSettler._cumulative_pnl` | in-memory | futures daily MTM (not 100/0 binary) |
| I | `validator_outcomes.jsonl` | JSONL | per-bucket realized tally off the settlement stream |
| J | `options_position_tracker` | in-mem (DX IPC) | options-overlay unrealized |

**Root cause:** there is no append-only event log of fills + settlements, and no single store derives all money figures from it. Because the totals are *independently accumulated* rather than *projected from a shared log*, they can only drift.

PR #501 stopped the bleeding — it fixed the display bugs that falsified the on-screen numbers (ISO-ts parse, cash-vs-equity NAV, residual-realized, qty/quantity, Sortino split), deduped the PerModelTracker double-count, and added `PnLTracker.check_accounting_consistency()` (the conserved identity `cash + open_cost_basis − realized == initial`) wired as a soft warning. But PR #501 did **not** make any store canonical — B remains the de-facto master by convention, not by construction. This ADR proposes the structural cure.

## Decision

**Elevate `PnLTracker` to the explicit sole authoritative ledger, backed by an append-only event log. Everything else becomes a read-model projection. Add a reconcile-assert that fails loudly when projections disagree.**

`PnLTracker` is already the least-bad master (only store persisted across restarts, the one risk/kill-switch/strategy-bankroll read, the one the dashboard + CLI parse, the one that overwrites the paper client on boot). The change is to stop treating its running totals as primary and start *deriving* them from a log.

### 1. Append-only event log (one table, all domains)

```sql
CREATE TABLE paper_ledger_events (
    seq             BIGSERIAL PRIMARY KEY,            -- append-only monotonic
    domain          TEXT        NOT NULL,
    account         TEXT        NOT NULL DEFAULT 'paper',
    event_type      TEXT        NOT NULL
                    CHECK (event_type IN ('fill','settlement','mtm','adjustment')),
    contract_id     TEXT        NOT NULL,
    side            TEXT        NOT NULL,             -- YES/NO/BUY/SELL/UNKNOWN
    quantity        INTEGER     NOT NULL,             -- signed; +open, -close
    price_cents     BIGINT      NOT NULL,             -- fill price; binary settle 100/0; mtm=mark
    fee_cents       BIGINT      NOT NULL DEFAULT 0,
    multiplier      INTEGER     NOT NULL DEFAULT 1,   -- futures contract multiplier (store H)
    realized_pnl_cents BIGINT,                        -- NULL for opens; set on closes/settles/mtm
    occurred_at     TIMESTAMPTZ NOT NULL,
    trace_id        TEXT,
    idempotency_key TEXT        NOT NULL,
    UNIQUE (domain, account, idempotency_key)
);
CREATE INDEX ix_ledger_domain_seq ON paper_ledger_events (domain, account, seq);
```

`idempotency_key = f"{event_type}|{contract_id}|{occurred_at_iso}|{order_or_settle_id}"`. The `UNIQUE` + `INSERT … ON CONFLICT DO NOTHING` makes **every** write idempotent — settlement replays (store F's old bug), mirror calls, crash double-fires all become no-ops. This single guard's absence is the root cause.

The `mtm` event type + `multiplier` column exist specifically so the ADR-003 futures book (store H, live at `futures_share=0.30`) is representable: futures P&L is daily mark-to-market on a running cumulative, not binary 100/0 settlement. A futures `mtm` event carries that day's `realized_pnl_cents` delta; the fold sums deltas to the cumulative.

### 2. Authoritative state is a fold over the log

`PnLTracker` keeps its FIFO math, but its JSON checkpoint becomes a *cache/snapshot* of the fold, not an independent ledger. On every fill/settlement/mtm:

1. Append one row (`ON CONFLICT DO NOTHING`; if it no-ops, the event was already applied — skip the rest).
2. Apply to in-memory `PnLTracker` exactly as today (`record_fill` *with `fee_cents`*, `record_settlement`).
3. Write the JSON snapshot (unchanged atomic tmp+rename path).

Derived quantities:
- **Realized** = Σ `realized_pnl_cents` over settlement + closing-fill + mtm events.
- **Cash** = initial − Σ(open cost + fee) + Σ(close proceeds − fee) + Σ payouts ± Σ mtm.
- **Unrealized** = Σ over open lots `(mark − entry) × qty × multiplier`.
- **Equity** = initial + realized + unrealized (the one formula, adopted everywhere — already done in PR #501 HIGH-1).

The `PnLTracker.check_accounting_consistency()` invariant added in PR #501 becomes the fold's built-in audit: after replaying the log, the residual must be ≤ tolerance.

### 3. Settlement is idempotent

`settle_contract` appends a `settlement` event keyed `settlement|{cid}|{settled_at}|{settle_id}`. The `PaperMarketClient.settle_contract` mirror call is *retired* — the paper client becomes a pure projection rebuilt from the log on read, so there is no second formula to reconcile (kills store A as an independent ledger). The empty-side suppression (audit MEDIUM-3) is removed: the event is always appended (money side + log atomic); a `side_known` flag lets EXPLAIN consumers opt out downstream — closing MEDIUM-3 *without* re-opening the cascade it guarded against.

### 4. Restart rehydration

On boot, rebuild `PnLTracker` by folding `paper_ledger_events` from `seq=0` (or from the last snapshot's `seq` watermark, then replay the tail). The JSON checkpoint becomes an optimization — if it disagrees with the fold, the **fold wins** and a loud warning fires. `PaperMarketClient` is projected from the same fold, so the factory's restart cash-reseed (audit MEDIUM-5, fixed in PR #501) is replaced by an unconditional projection.

### 5. Everything reads it

- **Dashboard card / CLI / Grafana:** read the JSON snapshot / `equity_cents` (PR #501 already aligned the formulas + parse).
- **`positions_ledger` (C) / reconciler:** projection of the fold's open positions, labelled "derived."
- **`PerModelTracker` (F):** subscribes to the log with the idempotency seen-set (PR #501 already added the seen-set; this makes the log the source).
- **PG `paper_trading_*` (D) + phantom `festina_shadow_equity`:** **deleted** (PR #501 already repointed the festina endpoint).
- **Critic-found producers (G/H/I):** `copy_trade_executor`, the equities Alpaca residual, and `mtm_settler` must each get an explicit **producer** that appends to the log, or be documented as out-of-scope sub-books with clearly-labelled views. **The fold as designed only instruments the LiveTrader path — these need their own append calls. Do not declare the SoT "canonical" until all four critic-found stores either produce into the log or are explicitly scoped out.**
- **Reconcile-assert (new):** a service that folds the log, compares to the JSON snapshot *and* the broker's `get_positions()/get_balance_cents()`, and raises CRITICAL (optionally a *soft* halt, never the trading kill switch) on any mismatch beyond tolerance. This is the loud-failure backstop the system has never had at the cross-store level (PR #501 added it at the single-tracker level).

## Phased rollout (each phase independently revertible)

1. **[done — PR #501]** Display-bug fixes + single-tracker accounting invariant + MEDIUM-3 (always-publish + `side_known` opt-out). No schema change.
2. **[done]** Full shadow substrate, switches no authority:
   - migration 028 `paper_ledger_events` + `src/sibyl/learning/paper_ledger.py`: `append_event` (idempotent `ON CONFLICT DO NOTHING`, fail-soft), `fold_to_tracker` (replays fills via `record_fill` + settlements via `settle_contract` — the exact live methods, so the fold is byte-identical), `fold_matches_tracker` (per-domain cash/realized-delta assert), `seed_events_from_tracker` (backfill the open book at soak start).
   - **Producers**: `LiveTrader._on_fill` (fill events) AND `LiveTrader._settle_expired` (settlement events), both behind `SIBYL_PAPER_LEDGER_SHADOW=1` (off by default, fail-soft).
   - **Soak job**: `scripts/paper_ledger_soak.py` folds each book's log and compares to the live checkpoint, fires a `WebhookNotifier` alert + exits non-zero on drift. Driven by `sibyl-paper-ledger-soak.{service,timer}` (daily 11:30 UTC). No-op ("skipped") per domain until events accumulate, so it is safe to enable before the producer flag is set.
3. **[done — non-LiveTrader producers wired / dispositions recorded]** The phase-3 gate: every store that owns paper money must either produce into the log or be explicitly scoped out. A forensic sweep (4 parallel investigations + synthesis, 2026-05-31) found that the *binding* gap (audit GAP 7) is money written off a **non-LiveTrader loop** — and the load-bearing one is the **equities Alpaca residual** (`scripts/paper_equities.py`), not the options tracker. Dispositions:

   **NEEDS-PRODUCER (wired):**
   - **Equities Alpaca residual** (`scripts/paper_equities.py`, runs on `sibyl-equities-{snapshot,rebalance}.service` — NOT LiveTrader, zero prior ledger wiring). It uses NOTIONAL orders, so the trade log carries no fill price×qty and there is no FIFO to fold — only a per-close `realized_pnl_cents`. Producer emits an **`adjustment`** event carrying that realized delta (`_shadow_ledger_realized` at the `close` / `rebalance_sell` sites, behind `SIBYL_PAPER_LEDGER_SHADOW=1`, fail-soft). `fold_to_tracker` now applies `adjustment` via `PnLTracker.record_adjustment` (books realized+cash, invariant-preserving); the soak uses `fold_realized_matches` (realized-to-realized vs `paper_equities_state.json:realized_pnl_cents`, since this book has no PnLTracker checkpoint).

   **SCOPE-OUT (labelled, verified by grep):**
   - **G `copy_pnl_state.json`** — kill-switch latch, not a money ledger. Its `daily_pnl_cents` is fed only by `on_copy_settlement` (`copy_trade_executor.py:670`), which has **zero** production callers; `_check_kill_switch` resets it to 0 each UTC day. *(The real copy book — `paper_copy_trader_state.json` / `paper_realized_cents` on the `sibyl copy run` loop — is a genuine non-LiveTrader money path; deferred to a fast-follow producer, tracked below.)*
   - **H `mtm_settler._cumulative_pnl`** — backtest-only substrate. Sole instantiation is `walk_forward_live.py` behind `enable_futures_pipeline=False`; `publish_mtm` has no live caller and no live `MtmSubscriber`. The running paper futures book (`sibyl-paper-futures.service` → LiveTrader, domain=futures) realizes through `PnLTracker.record_fill` + `settle_contract` (via `_make_futures_settler`), so it is **already covered** by the phase-2 producers. *(A2 update: the fold's `mtm`-skip is no longer a gap — `fold_to_tracker` now applies `mtm` via `PnLTracker.record_mtm`, completing the schema contract. A live MTM **producer** is still deferred until daily-MTM futures accounting is actually adopted; the binary settlement producer covers today's paper futures book.)*
   - **I `validator_outcomes.jsonl`** — derived validator-accuracy read-model. `ValidatorOutcomeRecorder` is a SettlementBus subscriber that re-buckets the same `realized_pnl_cents` the canonical tracker already owns; consumed only by the tournament leaderboard / Brier-IC analytics, never as authoritative cash. A producer would double-count (violates the §120 invariant).
   - **J `options_position_tracker`** — unrealized-only monitoring projection of OCaml DX option-leg marks read from `/tmp/sibyl-dx/positions.json`; holds no realized P&L or cash and never persists. Not a ledger.

   **Copy-book producer [done — PR #516]:** `copy_cli._shadow_ledger_copy_realized` emits `adjustment` events (`domain="copy"`) per exit; soak folds it via the explicit copy path. The last uninstrumented non-LiveTrader paper money path.
3a. **[done — A1, live-money coverage]** Extended the shadow discipline to live ($100 Kalshi / Public.com): the LiveTrader producers now tag `account` ('live' vs 'paper' via `_ledger_account`) so live + paper books for the same domain don't collide on `UNIQUE(domain, account, idempotency_key)`; `reconcile_on_boot` and the soak (`run_soak` live-book discovery via `SIBYL_LIVE_BOOKS`, `account='live'` fold) cover live too. Still shadow — `SIBYL_PAPER_LEDGER_CANONICAL` stays unset for live as well. Live cutover is gated on the *paper* cutover proving the pattern first.
4. **Reconcile-assert service** — soak it reading the shadow fold vs JSON vs broker; tune tolerance.
3a. **[done — copy-book producer]** The phase-3 follow-up: `copy_cli.py` (`sibyl copy run`, a non-LiveTrader loop) now emits an `adjustment` event per exit (`_shadow_ledger_copy_realized`, `domain="copy"`, behind the shadow flag). The soak folds the copy book via `fold_realized_matches` (its state lives outside `data/`, at `SIBYL_COPY_STATE_PATH`, default the gmk path). Added to the producer-registry allowlist. This was the last uninstrumented non-LiveTrader money path.
4. **[done — fold ↔ snapshot ↔ broker]** The soak now composes all three legs: it computes fold-vs-snapshot directly and reads the broker-vs-snapshot leg from `daily_reconcile`'s history (`data/reconciliation/<target>/_history.jsonl`) via `_broker_leg`. A book is `ok` only if the fold leg matches AND the broker leg is clean — the full reconcile-assert, reusing the existing broker I/O rather than duplicating it.
5. **[done — FLAG-GATED, default OFF]** `reconcile_on_boot` (`SIBYL_PAPER_LEDGER_CANONICAL=1`) folds the log at boot and lets it win over the checkpoint on disagreement — EXCEPT a critical **completeness guard**: if the fold's realized is materially LOWER than the checkpoint's, the log is presumptively partial/seeded (a seed only captures open positions, not closed history), so the checkpoint is kept rather than clobbered. Default (flag unset) is a strict no-op; fail-soft to the checkpoint on any error. Cutover activation remains an operator decision gated on a clean `--require-all` soak.
6. **Dead stores — demote, not delete (revised after verification).** The audit framed PG `paper_trading_*` (D) as orphaned, but `scripts/migrate_json_to_pg.py` actively reads/writes them (a dormant JSON↔PG migration/export utility), so dropping them would break a real tool for no correctness gain. They are **demoted to labelled legacy stores** (documented here) rather than dropped. The dead `total_pnl_cents` (H14, `paper_client.py:582`) stays — rated lowest-priority twice; deleting tested diagnostic code is pure churn. `positions_ledger`/`festina_shadow_pnl` remain labelled secondary views.
7. **[done — cutover backfill gate]** `scripts/paper_ledger_soak.py --require-all` is the one-time pre-cutover assert: it treats a `skipped` (empty-log) book as a FAILURE, so cutover cannot proceed until EVERY book has a non-empty, matching log. Run it immediately before flipping `SIBYL_PAPER_LEDGER_CANONICAL=1`. (The per-domain `Σ events == realized/cash` assertion is the soak's `fold_matches_tracker`/`fold_realized_matches`, run continuously.)

## Consequences

**Positive:** one idempotent log is the source; every other money figure is a verifiable projection; silent drift becomes a paged incident; settlement replay/double-count is structurally impossible (the `UNIQUE` key); futures MTM and binary settlement share one schema.

**Negative / risk:** a real schema + migration; the fold-on-boot adds startup cost (mitigated by the snapshot watermark); the 4 critic-found stores are extra wiring that must not be forgotten (explicit gate in phase 3); the cutover (phase 5) is the one irreversible-ish step and is gated behind the phase-4 soak.

**Why not now / why an ADR:** the cure touches the money hot path across 10 stores and 3 entrypoints (LiveTrader, copy_cli, futures MTM). Per the audit's own migration plan it must be gated behind a shadow-soak reconcile-assert that proves the fold equals the live tracker before anything switches. PR #501 deliberately shipped only the read-side corrections + the single-tracker invariant so the operator regains trust in today's numbers immediately, while this structural work proceeds behind a soak.

## Revisit triggers

- The phase-2 shadow fold disagrees with the live `PnLTracker` by > tolerance for any domain → investigate before proceeding (likely an un-instrumented mutation site).
- A new money-bearing store appears that is neither a log producer nor a labelled projection → it is a regression of this ADR's core invariant; add a CI test pinning "no new independent money tally."
