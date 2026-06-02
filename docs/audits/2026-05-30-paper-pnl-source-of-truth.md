# Paper-Trading P&L Audit: Why The Numbers Can't Be Trusted, And The Canonical Fix

**Date:** 2026-05-30
**Method:** multi-agent forensic audit — 9 parallel surface readers → divergence cartographer (16 hypotheses) → 15 adversarial verifiers → synthesis → completeness critic. Three headline findings independently re-verified against source by hand (see §0).
**Scope:** every store that holds or reports paper-trading cash / positions / realized-PnL, traced to file:line.
**Verdict:** the operator's distrust is fully justified — there is no single source of truth. There are **at least ten** money-bearing stores (six in the live paper loop + four found by the completeness critic), several display bugs that silently falsify the numbers the operator actually reads, and zero cross-store reconciliation that fails loudly.

---

## 0. Hand-verified ground truth (do not re-litigate these three)

| Finding | Writer | Reader(s) | Confirmed at |
|---|---|---|---|
| **CRITICAL-1** ISO-vs-float ts collapses windowed P&L | `pnl_tracker.py:516` writes `"ts": datetime.now(UTC).isoformat()` | `portal_routes.py:2803` + `paper_cli.py:96` parse `float(h.get("ts"))` inside `except (TypeError, ValueError): continue` | read 2026-05-30 ✓ |
| **HIGH-1** Grafana NAV uses the formula the code calls wrong | — | `metrics.py:737` `nav_usd = (cash + unreal + real)/100` | `pnl_tracker.py:312` docstring **explicitly warns against** `cash + unrealized`; canonical is `initial+real+unreal` (`:320`) ✓ |
| **CRITICAL-2** Equities realized PnL is a residual plug; win-rate hardcoded 0% | `scripts/paper_equities.py:420` `winning_trades = 0`; `:424` `realized = equity − initial − unrealized` | dashboard equities row | read 2026-05-30 ✓ |

These three are real bugs, not LLM speculation. They are the highest trust-per-line fixes.

---

## 1. TL;DR

- **There is no canonical paper-trading ledger.** Money is tracked by ≥10 stores — `PnLTracker`/JSON checkpoint, `PaperMarketClient` in-RAM balance, PG `positions_ledger`, the orphaned PG `paper_trading_*` tables, `festina_shadow_pnl`, `PerModelTracker`, plus (critic-found) `copy_pnl_state.json`, `MarkToMarketSettler` futures cumulative, `validator_outcomes.jsonl`, and `options_position_tracker` — each updated by a *different code path off the same event* with *no reconciler that asserts they agree*.
- **The headline numbers the operator reads are corrupted by three confirmed display bugs**, not by deep accounting drift: (1) Day/Wk/Mo P&L silently collapses to all-time P&L (ts written ISO, parsed `float()`); (2) Grafana NAV uses a formula the code's own docstring labels WRONG; (3) the equities book's "realized PnL" is a residual plug and its win-rate is hardcoded 0%.
- **The canonical production strategy (Equities v7) is the worst-served book.** Its live FIFO P&L is never persisted (no `checkpoint_path`), the dashboard reads a once-daily Alpaca *residual* snapshot instead, and horizon-soak variants (`paper_equities_250d_state.json`) are read by *nothing* because every reader keys on the bare filename. (⚠️ confirm the active systemd `--config` before acting — see CRITICAL-3 caveat.)
- **Two stores are effectively dead** — the PG `paper_trading_*` tables (never written by `src/`) and `festina_shadow_equity` (a table no migration creates, queried forever into an empty fallback). Both *look* authoritative and silently serve stale/zero numbers.
- **One-line fix direction:** **elevate `PnLTracker` + its JSON checkpoint to the explicit sole authoritative ledger; rebuild it from an append-only fills+settlements event log; demote every other store to a read-model projection; add a reconcile-assert that halts loudly when projections disagree.**

---

## 2. The money-flow map

```
                          ┌──────────────────────────────────────────────────────────┐
                          │  ONE FILL (TradeExecutor.place_order, trade_executor.py:724)│
                          └──────────────────────────────────────────────────────────┘
                                     │                                  │
              ┌──────────────────────┘                                  └───────────────────────┐
              ▼  (inside place_order)                                                            ▼ (on_fill callback)
   ┌───────────────────────────┐                                              ┌──────────────────────────────────┐
   │ STORE A: PaperMarketClient │  charges FEE (paper_client.py:538)           │ STORE B: PnLTracker (FIFO)        │
   │ _balance_cents, _positions │  ── in-RAM only, NO persistence ──           │ _cash_cents,_realized,_unrealized │  ← NO fee (pnl_tracker.py:104)
   │ (markets/paper_client.py)  │  discarded+reseeded every restart            │ total_equity = init+real+unreal   │
   └───────────────────────────┘  (factory.py:1628/1636)                       │ (monitoring/pnl_tracker.py)       │
              │                                                                └──────────────────────────────────┘
              │ reconciler "broker leg"                                                     │ save_checkpoint (atomic tmp+rename, pnl_tracker.py:549)
              │ (live_trader.py:1964)                                                       ▼
              │                                              ┌──────────────────────────────────────────────────────┐
              └────────── compared each cycle ─────────────►│  data/paper_<domain>_state.json   ◄── THE DE-FACTO TRUTH│
                                                            │  (read by dashboard, CLI, metrics, architect, LLM)     │
                                                            └──────────────────────────────────────────────────────┘
                                                                 │              │              │              │
            ┌────────────────────────────────────────────────────┘              │              │              └──────────────┐
            ▼                                                                     ▼              ▼                             ▼
  STORE C: PG positions_ledger                                        STORE F: PerModelTracker   READ SURFACES         SETTLEMENT FAN-OUT
  (positions/ledger.py)                                              data/per_model_tracker/    (portal card, CLI,     SettlementEvent →
  cost-basis only, NO PnL                                            <domain>.json              Grafana, Risk page)    PgEventBus → sibyl_events
  refreshed every 10min by                                          += event.realized (no dedup) each parse the SAME    (replayed on restart →
  bare crontab (paper.py:153)                                       double-counts on restart     JSON but DIFFERENTLY  STORE F double-counts)

  ── ENTIRELY DISCONNECTED FROM THE LIVE LOOP ──
  STORE D: PG paper_trading_* tables          STORE E: festina_shadow_pnl (real) + festina_shadow_equity (PHANTOM)
  PaperTradingStateDB never instantiated      hypothetical $10k-notional excess-return book; the dashboard endpoint
  in src/ (paper_state_db.py) — write-once     /api/portal/festina/shadow-pnl queries a table NO migration creates →
  stale snapshot from manual migration         returns cumulative_excess_cents:0 forever (portal_routes.py:5057)

  ── FOUND BY COMPLETENESS CRITIC, OUTSIDE THE LIVETRADER LOOP (not yet in any fold) ──
  STORE G: copy_pnl_state.json  (copy_trade_executor.py:226/670 — own daily-loss kill switch, copy_cli entrypoint)
  STORE H: MarkToMarketSettler._cumulative_pnl  (mtm_settler.py:79/125 — futures DAILY MTM, NOT 100/0 binary; ADR-003 live @ 0.30 share)
  STORE I: validator_outcomes.jsonl  (validator_outcome_ledger.py:233/286 — per-bucket total_pnl_cents off the SAME settlement stream)
  STORE J: options_position_tracker  (options_position_tracker.py:49/205 — unrealized from /tmp/sibyl-dx IPC, disjoint from PnLTracker)
```

**Where the truth forks, in prose.** A single fill mutates **A** (with fees) inside `place_order` and **B** (without fees) in the `on_fill` callback — two ledgers, two FIFO dicts, two cash counters, from one event. **B** is serialized to JSON and is what every human-facing surface reads, so **B is the de-facto master** — but it is never reconciled against **A** except by a per-cycle balance diff that can trip the kill switch. **C** (positions_ledger) is a 10-minute-stale projection of the JSON that stores *no* PnL yet is labelled "the single canonical source of truth" in its own docstring. **D** (PG paper_trading tables) is a fully-built access layer (`PaperTradingStateDB`) that *nothing in `src/` ever calls*. **E** (Festina) is a separate hypothetical equities book whose one live dashboard endpoint queries a non-existent table. **F** (PerModelTracker) keeps a realized-PnL tally that only ever `+=` the event and double-counts on every restart. **G–J** (critic-found) are four more independent tallies, three of which (**G** copy-trade, **H** futures MTM, **I** validator outcomes) run off *different entrypoints/loops entirely*, so the §5 fold — which only instruments the LiveTrader fill/settlement path — would not capture them without explicit producers.

---

## 3. Confirmed divergences (ranked by severity)

### CRITICAL-1 — Day/Wk/Mo P&L silently collapses to all-time P&L (H2, hand-verified)

- **Mechanism:** `save_checkpoint` writes each history row's timestamp as an ISO-8601 string (`"ts": datetime.now(UTC).isoformat()`, `pnl_tracker.py:516`). Both windowed readers parse it with `float()`: `ts = float(h.get("ts") or 0)` inside `except (TypeError, ValueError): continue` (`portal_routes.py:2803-2805`; identical `paper_cli.py:96`). `float("2026-05-30T12:34:56+00:00")` raises `ValueError`, **every** row is skipped, `ref_equity` stays `None`, fallback uses `history[0]` — the oldest snapshot.
- **Wrong number:** On the portal card and `sibyl paper status`, **Day P&L == Wk P&L == Mo P&L == all-time P&L** for every domain. The Risk page parses the same field correctly with `datetime.fromisoformat` (`portal_routes.py:867`), so the two pages contradict each other on identical data.
- **Fix:** Replace the `float()` parse in both `_pnl_window` definitions with one shared ISO-aware `_row_ts` helper (handles numeric *and* ISO → epoch seconds). Unit test asserting `day_pnl != mo_pnl` for a >30-day synthetic ISO history.

### CRITICAL-2 — Equities "realized PnL" is a residual plug; win-rate hardcoded 0% (H4, hand-verified)

- **Mechanism:** `scripts/paper_equities.py` computes `realized_pnl_cents = equity_cents - initial_equity_cents - unrealized_pnl_cents` (`:424`) — never a sum of closed trades — and sets `winning_trades = 0` unconditionally (`:420`, with a comment admitting it). The true FIFO realized number from `PnLTracker` is never persisted for equities because the Alpaca config sets no `checkpoint_path`, so `live_trader.py:436` no-ops the writer.
- **Wrong number:** Equities **win-rate is permanently 0%**. "Realized PnL" absorbs dividends, fees, baseline error, and any unrealized mis-mark. If the Alpaca account was ever funded ≠ the hardcoded $25,000 default (`paper_equities.py:523`), realized is off by that constant every snapshot.
- **Fix:** Reconstruct FIFO closed-trade P&L from `data/paper_equities_trades.jsonl` (already written) or Alpaca close-order `filled_avg_price`; set `realized` + `winning_trades` from it; make `equity = initial + realized + unrealized` a CHECK (assert within epsilon), not the definition.

### CRITICAL-3 — The canonical equities book may be invisible / wrong-by-filename (H3 partial) ⚠️ CONFIRM FIRST

- **Mechanism:** discovery glob is `data_dir.glob("paper_state_*.json")` (`ops_dashboard.py:348`) plus a registry keyed on bare `paper_equities_state.json` (`ops_dashboard.py:63`). Horizon-soak services write `paper_equities_250d_state.json`/`_120d` (`configs/paper_equities_250d.toml:47`) — which start `paper_equities_`, not `paper_state_`, so the glob never matches.
- **Wrong number:** the horizon-soak equities books may be read by no panel/metric/reconciler.
- **✅ RESOLVED (2026-05-31):** confirmed from the repo + gmk: `sibyl-paper-equities.service` runs `--config configs/paper_equities.toml`, which has **no `checkpoint_path`** → the canonical v7 book's LiveTrader never persists a FIFO checkpoint; its dashboard row is the once-daily Alpaca residual snapshot (`scripts/paper_equities.py --snapshot`, CRITICAL-2's domain — now fixed). The 5 horizon-soak variants (`paper_equities_{30,60,90,120,250}d.toml`) DO set `checkpoint_path` → were *invisible* to the readers, now discovered by the CRITICAL-3 glob fix. So: canonical v7 was *visible-but-degraded* (residual snapshot), horizon books were *fully invisible*; both addressed. No further filename work needed.
- **Fix (after confirming):** widen the glob to `paper_equities_*_state.json` with a stem→label parser, or enumerate horizon variants in all three reader keys; pin one writer to the bare canonical name.

### HIGH-1 — Grafana NAV uses the formula the code calls WRONG (H5, hand-verified)

- **Mechanism:** `metrics.py:737` computes `nav_usd = (cash + unreal + real)/100`. `total_equity_cents` is `initial + realized + unrealized` (`pnl_tracker.py:320`) and its docstring **explicitly warns** "Using this formula instead of cash + unrealized because cash decreases on buys while unrealized only captures the *change*" (`:312`). Portal/CLI use the equity formula; Grafana uses the cash formula.
- **Wrong number:** for any book holding open positions, **Grafana NAV < portal/CLI equity by the cost basis tied up in open positions**. (initial 1000, buy 1@50, mark 60 → portal 1010, Grafana 960.) Reconcile only when flat.
- **Fix:** `metrics.py:_collect_account_nav` prefer persisted `equity_cents`, else `initial + real + unreal`; drop the `cash` term; update gauge help text (`metrics.py:210`).

### HIGH-2 — PerModelTracker double-counts realized PnL on every restart (H8, confirmed)

- **Mechanism:** `PerModelTracker.on_settlement` does `metrics.realized_pnl_cents += event.realized_pnl_cents` (`model_tracker.py:87`) with no seen-set, persisted+rehydrated monotonically. It subscribes to a `PgEventBus` that on `start()` replays the last 24h (cap 200) of `sibyl_events` settlement rows (`pg_event_bus.py:299-398`) — and the bus docstring warns subscribers that count must dedupe by `contract_id+settled_at` (`:18-21`), which this doesn't. `sibyl_events` INSERTs with no `ON CONFLICT` (`:417`). Live on `SIBYL_REGISTRY_BACKEND=pg` (`run.py:190`).
- **Wrong number:** per-domain realized PnL reads **higher** than true `PnLTracker` by ~(events replayed × restart count), compounding. Feeds `portfolio_allocator` weighting → biases capital allocation.
- **Fix:** per-domain persisted seen-set keyed `f"{contract_id}|{settled_at.isoformat()}"`; early-return on hit. Defense-in-depth: UNIQUE partial index on `sibyl_events` + `ON CONFLICT DO NOTHING`.

### HIGH-3 — PG `paper_trading_*` tables are a stale write-once parallel ledger (H11, confirmed)

- **Mechanism:** `PaperTradingStateDB` has full transactional `save()`/`load()` (`paper_state_db.py:63-341`) but is **never instantiated in `src/`** — only the unit test + a stale docstring reference it. Only populator is one-shot `scripts/migrate_json_to_pg.py`. `SIBYL_REGISTRY_BACKEND=pg` gates *only* model/research registries (`registry.py:116`), **not** money state.
- **Wrong number:** `SELECT realized_pnl_cents FROM paper_trading_state` → P&L frozen at the last manual migration. An operator who sets `SIBYL_REGISTRY_BACKEND=pg` wrongly assumes paper P&L is now PG-backed.
- **Fix:** **delete** the four tables + `PaperTradingStateDB` + migrate functions (lowest-risk), or adopt PG canonical via a mirror in `save_checkpoint` behind a *new* explicit flag (don't overload `SIBYL_REGISTRY_BACKEND`).

### HIGH-4 — Festina dashboard P&L queries a table that doesn't exist (H12, confirmed)

- **Mechanism:** `/api/portal/festina/shadow-pnl` runs `SELECT ... FROM festina_shadow_equity` (`portal_routes.py:5057`), but **no migration creates that table** — only a doc-comment (`005_festina_shadow.py:16`) + a tombstone after its writer was deleted in PR #351. The `UndefinedTable` error is swallowed by a bare `except`, returning `series:[], cumulative_excess_cents:0, profitable:None` every call. Real data lives in `festina_shadow_pnl` (migration 022), read by the sibling `/api/festina/pnl` — but no front-end references either.
- **Wrong number:** "Is Festina profitable?" answered with a permanent authoritative-looking **0 / null**.
- **Fix:** repoint the query at `festina_shadow_pnl` (map `excess_pnl_cents ← hypothetical_pnl_cents`) or delete the dead endpoint; wire one endpoint into a page.

### MEDIUM-1 — qty/quantity key mismatch zeroes the options overlay's share view (H16, confirmed)

- **Mechanism:** `options_data_writer.py:432` reads `pos.get("qty", "0")`, but both writers serialize under `"quantity"` (`pnl_tracker.py:510`, `paper_equities.py:407` — the latter comment records the same 2026-05-28 incident). So `shares_held` is **always 0**, shipped into the OCaml IPC payload (`:461`).
- **Wrong number:** OCaml covered-call/collar/CSP strategies believe the book holds **zero shares of every name** — covered calls mis-classified as naked.
- **Fix:** `shares_held = int(float(pos.get("quantity", 0)))`. Round-trip unit test.

### MEDIUM-2 — Sortino computed two incompatible ways on card vs Risk page (H15, confirmed)

- **Mechanism:** Card/CLI `_compute_metrics` uses `sqrt(mean(neg²))`, no min-N, not annualized (`ops_dashboard.py:1586`). Risk page `_compute_sortino` uses `sqrt(sum(neg²)/N)`, requires N≥30, annualized ×√252 (`portal_routes.py:816`). Same `pnl_history`, both live.
- **Wrong number:** Risk-page Sortino ~an order of magnitude larger; for N<30 Risk page shows "—" while the card prints a finite number.
- **Fix:** one shared `sortino()` helper; label any intentional per-period vs annualized difference.

### MEDIUM-3 — Settlement books money but can suppress the learning event (H9, confirmed)

- **Mechanism:** in `_settle_expired`, the money side mutates unconditionally (`live_trader.py:2121` PnLTracker, `:2133` PaperMarketClient), but the `SettlementEvent` publish is *skipped* when `side` is empty/uninferable (`:2336-2347`, "bus event suppressed to avoid EXPLAIN cascade").
- **Wrong number:** for side-less positions, cash/realized move but `sibyl_events`, PerModelTracker, anomaly tickets, ValidatorOutcomeRecorder see nothing — learning-side realized PnL **undercounts** (inverse of HIGH-2). *(⚠️ critic GAP 3: the report's claim that `validator_outcomes.jsonl` runs before the guard and is unaffected needs its own call-site line proof — verify where the validator write sits relative to `:2336`.)*
- **Fix:** always publish; add `side_inferred: bool` to `SettlementEvent` so EXPLAIN consumers opt out, instead of the producer dropping the event. Money mutation + bus publish all-or-nothing.

### MEDIUM-4 — Fee asymmetry is latent (dormant at default) (H1, partial)

- **Mechanism:** `PaperMarketClient` charges `fee_cents` per fill (`paper_client.py:538`); `PnLTracker.record_fill` has no fee term. **But** `fee_per_contract_cents` defaults to **0** (`paper_client.py:129`), so the two cash figures move in lockstep today. (Note: the claimed `_estimate_fill_fee_cents` wiring into the tracker does **not** exist — asymmetry is total, not partial, the instant a non-zero fee is set.)
- **Wrong number:** none today; if a non-zero paper fee is ever set the reported (fee-free) book overstates equity by cumulative fees, and the growing gap can trip `reconciliation_escalation` on phantom drift.
- **Fix:** add `fee_cents` to `record_fill`, pass `sum(f.fee_cents for f in fills)` from `live_trader.py:1628`; or guard `fee_per_contract_cents=0` for paper.

### MEDIUM-5 — Restart cash re-seed is guarded on open positions (H7, partial)

- **Mechanism:** `client._balance_cents = pnl_tracker._cash_cents` runs only inside `if local_positions:` (`factory.py:1629-1636`). A flat-book restart with non-zero realized PnL leaves the paper client at fresh bankroll while the tracker carries realized. But reported equity comes from the tracker (persists correctly), and the empty-book guard (`live_trader.py:1884`) prevents a kill-switch trip — so this is dual-cash-display confusion + per-cycle alert noise, not corrupted headline P&L.
- **Fix:** move the cash re-seed out of the `if local_positions:` block (run unconditionally on restore).

### Ruled out

- **H6 (refuted):** Settlement cash-formula mismatch between `PnLTracker` (`basis+pnl`, rounded avg_entry) and `PaperMarketClient` (flat `100×qty`) — the `avg_entry` term **cancels algebraically** (`pnl_tracker.py:292` → 100×qty win / 0 loss, byte-identical to `paper_client.py:446-451`). Only a ≤1c-per-settlement realized-attribution rounding artifact on rare multi-fill positions.
- **H13 (mostly refuted):** "three disjoint Festina books" — `festina execute --paper` and `scripts/paper_equities.py` trade the **same** Alpaca paper account; a reconcile endpoint exists (`portal_routes.py:4925`). Residual gap is freshness + a two-path filename split, not fictional books.
- **H14 (latent):** `PaperMarketClient.total_pnl_cents` mark-to-mid property — **orphaned**, zero `src/` consumers. A dead trap (snaps to 50¢ mid on restart, no fees). Delete it.

---

## 4. Root cause

**Every divergence is a symptom of one architectural absence: there is no append-only event log of fills + settlements, and no single store derives all money figures from it.** Each consumer that wants money keeps its *own running total* and mutates it from whatever signal is convenient — `place_order` for the paper client, the `on_fill` callback for the tracker, the settlement bus for PerModelTracker, a 10-minute cron for positions_ledger, a once-daily Alpaca snapshot for equities, a separate `copy_cli` loop for copy-trade, a daily MTM channel for futures. Because the totals are *independently accumulated* rather than *projected from a shared log*, they can only drift, and nothing recomputes them from a common ground truth. The dead stores are the terminal form: a store wired to nothing still has running totals that *look* live. The display bugs (ts-float, cash-NAV, residual-realized, Sortino split) are the second-order consequence — with no canonical number to anchor to, each reader reimplements the math and gets it subtly wrong.

---

## 5. Canonical source-of-truth design

**Elevate `PnLTracker` to the explicit sole authoritative ledger, backed by an append-only event log. Everything else becomes a projection.** `PnLTracker` is already the least-bad master (only store persisted across restarts, only one risk/kill-switch/strategy-bankroll reads, the one the dashboard+CLI parse, the one that overwrites the paper client on boot). The change is to stop treating its running totals as primary and start *deriving* them from a log.

### 5.1 New append-only event log (one table, all domains)

```sql
CREATE TABLE paper_ledger_events (
    seq           BIGSERIAL PRIMARY KEY,            -- append-only monotonic
    domain        TEXT        NOT NULL,
    account       TEXT        NOT NULL DEFAULT 'paper',
    event_type    TEXT        NOT NULL CHECK (event_type IN ('fill','settlement','mtm','adjustment')),
    contract_id   TEXT        NOT NULL,
    side          TEXT        NOT NULL,             -- YES/NO/BUY/SELL/UNKNOWN
    quantity      INTEGER     NOT NULL,             -- signed; +open, -close
    price_cents   BIGINT      NOT NULL,             -- fill price; binary settle 100/0; mtm = mark
    fee_cents     BIGINT      NOT NULL DEFAULT 0,   -- charged on fills (closes the H1 gap)
    multiplier    INTEGER     NOT NULL DEFAULT 1,   -- futures contract multiplier (critic GAP 2)
    realized_pnl_cents BIGINT,                      -- NULL for opens; set on closes/settlements/mtm
    occurred_at   TIMESTAMPTZ NOT NULL,
    trace_id      TEXT,
    idempotency_key TEXT NOT NULL,
    UNIQUE (domain, account, idempotency_key)        -- INSERT ... ON CONFLICT DO NOTHING
);
CREATE INDEX ix_ledger_domain_seq ON paper_ledger_events (domain, account, seq);
```

`idempotency_key` = `f"{event_type}|{contract_id}|{occurred_at_iso}|{order_or_settle_id}"`. The `UNIQUE` + `ON CONFLICT DO NOTHING` makes **every** write idempotent — replays (HIGH-2), settlement mirror calls (MEDIUM-3), crash double-fires all become no-ops. This single guard's absence is the root cause.

> **Critic GAP 2 — futures:** an `mtm` event_type + `multiplier` column are added so daily mark-to-market (`mtm_settler.py:119` `daily_pnl = (settlement − prior)×qty×multiplier`) is representable. A futures `mtm` event carries that day's `realized_pnl_cents` delta; the fold sums deltas to the cumulative. Without this the design cannot host the ADR-003 futures book (live at `futures_share=0.30`).

### 5.2 The authoritative state is a fold over the log

`PnLTracker` keeps its FIFO math but its JSON checkpoint becomes a *cache/snapshot* of the fold, not an independent ledger. On every fill/settlement/mtm:

1. Append one row (`ON CONFLICT DO NOTHING`; if it no-ops, skip the rest — already applied).
2. Apply to in-memory `PnLTracker` exactly as today (`record_fill` *now with `fee_cents`*, `record_settlement`).
3. Write the JSON snapshot (unchanged path, atomic tmp+rename).

**Realized** = `Σ realized_pnl_cents` over `settlement`+closing-`fill`+`mtm` events (FIFO lot-by-lot to kill the H6 rounding artifact). **Cash** = `initial − Σ(open cost+fee) + Σ(close proceeds−fee) + Σ payouts ± Σ mtm`. **Unrealized** = `Σ open lots (mark − entry)×qty×multiplier`. **Equity** = `initial + realized + unrealized` (the one formula, `pnl_tracker.py:320`, adopted everywhere → HIGH-1 fixed). **Fees now live in the log** → paper client and tracker structurally cannot disagree (MEDIUM-4 closed).

### 5.3 Settlement updates it idempotently

`settle_contract` appends a `settlement` event with `idempotency_key = "settlement|{cid}|{settled_at}|{settle_id}"`. The `PaperMarketClient.settle_contract` mirror (`live_trader.py:2133`) is *retired* — the paper client becomes a pure projection rebuilt from the log on read; no second formula to reconcile. The empty-side suppression (MEDIUM-3) is removed: the event is always appended (money + log atomic); a `side_known` flag lets EXPLAIN consumers opt out downstream.

### 5.4 Restart rehydration

On boot, rebuild `PnLTracker` by **folding `paper_ledger_events` from `seq=0`** (or from the last snapshot's `seq` watermark, then replay the tail). The JSON checkpoint becomes an optimization — if it disagrees with the fold, the fold wins and a loud warning fires. `PaperMarketClient` is projected from the same fold, so the guarded re-seed (MEDIUM-5) is replaced by an unconditional projection.

### 5.5 How everything reads it

- **Dashboard card / CLI:** read the JSON snapshot, after the ts-float (CRITICAL-1) + one-equity-formula fixes.
- **Grafana `/metrics`:** read `equity_cents` from the snapshot, not `cash+real+unreal` (HIGH-1).
- **positions_ledger / reconciler:** a *projection of the fold's open positions*; for paper it's a read-model, labelled "derived."
- **PerModelTracker:** subscribes to the log with the `idempotency_key` seen-set (HIGH-2).
- **PG `paper_trading_*` + `festina_shadow_equity`:** **deleted** (HIGH-3, HIGH-4).
- **Critic-found producers (GAP 1/7):** `copy_trade_executor` (`copy_pnl_state.json`), the once-daily equities Alpaca residual, and `mtm_settler` must each get an explicit **producer** that appends to the log, or they remain independent tallies. The fold as designed only instruments the LiveTrader path — these need their own append calls. **This is the central completeness gap for the refactor; do not declare the SoT "canonical" until all four critic-found stores either produce into the log or are explicitly documented as out-of-scope sub-books with their own labelled views.**
- **Reconcile-assert (new):** a cron/service that folds the log, compares to the JSON snapshot *and* the broker's `get_positions()/get_balance_cents()`, and **alerts/halts loudly** on any mismatch beyond tolerance. The piece that turns silent drift into a paged incident.

---

## 6. Migration / reconciliation plan (ordered, low-risk)

1. **Land display-bug fixes first (no schema change, immediate trust win):** CRITICAL-1 (ts parse), HIGH-1 (NAV formula), MEDIUM-2 (Sortino helper), MEDIUM-1 (qty→quantity). Pure read-side corrections; ship behind no flag.
2. **Fix equities realized PnL (CRITICAL-2):** FIFO realized + real win-count from the trade log. **Then CRITICAL-3:** confirm the active systemd `--config` + `checkpoint_path` on gmk *before* touching filenames; teach readers the horizon variants only after.
3. **Add the idempotency seen-set to PerModelTracker (HIGH-2)** — smallest, most local; protects PG-replay + retry paths immediately.
4. **Create `paper_ledger_events`** (new migration). Backfill from `data/paper_<domain>_state.json` `pnl_history`/`fills_fifo` + `settlements.jsonl`. Run in **shadow**: append events alongside existing writes, fold them, **assert the fold equals the live `PnLTracker`** — log divergences, don't switch.
5. **Wire the critic-found producers (GAP 7):** add append calls for copy-trade (`copy_trade_executor.py:670`), futures MTM (`mtm_settler.py:125`), and the equities Alpaca residual — or explicitly scope them out with labelled secondary views. Resolve before cutover.
6. **Add the reconcile-assert service.** Soak it reading shadow fold vs JSON vs broker. Tune tolerance. The loud-failure backstop the system has never had.
7. **Cut over:** make the fold authoritative, JSON the snapshot. Retire the `PaperMarketClient.settle_contract` mirror, the empty-side suppression (MEDIUM-3), the guarded restart re-seed (MEDIUM-5). Charge fees in `record_fill` (MEDIUM-4).
8. **Delete dead stores:** drop PG `paper_trading_*` (HIGH-3), `festina_shadow_equity` (HIGH-4); repoint/delete `/api/portal/festina/shadow-pnl`; delete `PaperMarketClient.total_pnl_cents` (H14). CI test pinning "no second money store re-appears."
9. **Backfill check:** assert `Σ events == JSON realized/cash` per domain at cutover; any delta logged as a one-time `event_type='adjustment'` so the log self-documents the seam.

**Assert step that fails loudly:** the reconcile service computes `fold_equity`, `snapshot_equity`, `broker_equity` per domain and raises CRITICAL (optionally a *soft* halt, not the trading kill switch) when `|fold − snapshot| > 1c` or `|fold − broker| > tolerance`. Today nothing does this — the reconciler only diffs two of ten stores and doesn't even read equity.

---

## 7. Quick wins vs deep fixes

**This week (read-side only, zero schema risk, restores trust in what's already on screen):**
- CRITICAL-1: ts-float → ISO parse in `portal_routes.py:2803` + `paper_cli.py:96` (shared helper). *Highest trust-per-line fix.*
- HIGH-1: `metrics.py:737` NAV → `equity_cents` / `initial+real+unreal`.
- MEDIUM-1: `options_data_writer.py:432` `qty`→`quantity`.
- MEDIUM-2: one shared `sortino()` helper.
- HIGH-2: PerModelTracker seen-set (small, local; stops a compounding corruption).
- HIGH-4: repoint or delete the phantom `festina_shadow_equity` query.
- CRITICAL-2: equities `winning_trades`/`realized` from the trade log (no schema change — log already exists).

**The proper refactor (multi-PR, gated by the reconcile-assert soak):**
- The `paper_ledger_events` append-only log + fold-based rehydration (§5), including the `mtm`/`multiplier` extension for futures and producers for all critic-found stores.
- Retire `PaperMarketClient` cash/PnL as a parallel ledger; project it from the fold.
- Delete the two dead PG/Festina stores; demote `positions_ledger`/`festina_shadow_pnl` to labelled secondary views.
- The reconcile-assert service — the missing loud-failure backstop.
- CRITICAL-3 canonical-filename unification (confirm the active equities config first).

**Net:** the quick wins alone make every number the operator *currently looks at* correct or correctly-labelled. The deep fix makes them *structurally incapable of silently diverging again*, because they'd all be folds of one idempotent log instead of ten independently-accumulated tallies.

---

## Appendix — completeness-critic gaps (must address in the refactor)

| Gap | Store / issue | Where |
|---|---|---|
| 1 | **copy_pnl_state.json** — 7th store, own daily-loss kill switch, separate `copy_cli` entrypoint | `copy_trade_executor.py:226/229/670`, `copy_cli.py:245` |
| 2 | **MarkToMarketSettler futures cumulative** — daily MTM, NOT 100/0 binary; §5 schema extended with `mtm`+`multiplier` | `mtm_settler.py:79/119/125/185` |
| 3 | **validator_outcomes.jsonl** — per-bucket realized tally off the same settlement stream; MEDIUM-3 "unaffected" claim needs call-site proof | `validator_outcome_ledger.py:233/286` |
| 4 | **options_position_tracker** — own unrealized from `/tmp/sibyl-dx` IPC, disjoint from PnLTracker | `options_position_tracker.py:49/205` |
| 5 | **CRITICAL-3 under-verified** — confirm active equities `--config` on gmk before filename work | `systemctl --user cat sibyl-paper-equities*.service` |
| 6 | **weather pair_trader/tail_harvester bankrolls** — mirror equity for Kelly, NOT independent ledgers; but trace which equity number feeds `update_bankroll` (HIGH-1 contamination risk) | `pair_trader.py:87`, `tail_harvester.py:113` |
| 7 | **Non-LiveTrader producers** — copy-trade, equities Alpaca residual, futures MTM write money outside the fold's view; the SoT design only instruments the LiveTrader path | §5.2 vs `copy_trade_executor.py:670`, `mtm_settler.py:119`, `scripts/paper_equities.py` |
