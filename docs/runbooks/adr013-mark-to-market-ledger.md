# Operator runbook — mark-to-market paper ledger (ADR-013)

Operator guide for the append-only paper-trading ledger and its **mark-to-market
(MTM)** producer. Covers how to seed a book with its realized baseline, the four
event producers (including the futures `mtm` daily-variation path), the three-way
fold ↔ snapshot ↔ broker assertion the soak runs, and which books are
deliberately excluded from the cutover gate.

> **Numbering note.** This work was originally filed as **ADR-009**, then
> renumbered to **[ADR-013: Canonical Paper-Trading Ledger](../adr/013-canonical-paper-ledger.md)**
> on 2026-06-02 to resolve a collision with
> [ADR-009: Cross-Language Differential Testing](../adr/009-xlang-differential-testing.md)
> (which kept 009). On 2026-06-04 all code, schema, systemd-unit, and test
> strings were canonicalized from `ADR-009` to `ADR-013`, so a fresh checkout
> has no lingering "ADR-009 ledger" references. Old commits/PRs that say
> "ADR-009 paper ledger" mean this (ADR-013).

## What this is

The 2026-05-30 P&L audit (`docs/audits/2026-05-30-paper-pnl-source-of-truth.md`)
found paper money tracked by ≥10 independently-accumulated stores with **no
reconciler asserting they agree**. The cure is one append-only event log,
`paper_ledger_events` (migration `028`), from which every money figure can be
re-derived by folding the log. Today the ledger runs in **shadow**: the live
`PnLTracker` JSON checkpoint stays canonical, and a daily soak proves a fold of
the log reproduces it before any cutover.

Source of truth:
- `src/sibyl/learning/paper_ledger.py` — producers (`append_event`), the fold
  (`fold_to_tracker`), the seeds, and the shadow asserts.
- `src/sibyl/learning/paper_ledger_mtm.py` — the futures MTM producer
  (`LedgerMtmSubscriber`).
- `scripts/paper_ledger_soak.py` — the daily reconcile-assert.
- `sibyl-paper-ledger-soak.{service,timer}` (user scope) — daily 11:30 UTC kick.

Everything is **off by default and fail-soft**: no events are written unless
`SIBYL_PAPER_LEDGER_SHADOW=1` is set on the trader, and no append error ever
propagates back into the trading path.

## Event schema (one table, all domains)

`paper_ledger_events` carries four `event_type` values, each folded through the
**same** `PnLTracker` method the live path uses, so the fold can only diverge
from the live tracker if an event is missing or mis-recorded:

| `event_type` | Folded via | Carries | Producer |
|---|---|---|---|
| `fill` | `record_fill` | side, qty, price, fee | `LiveTrader._on_fill` |
| `settlement` | `settle_contract` | `price_cents` 100 (YES) / 0 (NO) | `LiveTrader._settle_expired` |
| `adjustment` | `record_adjustment` | `realized_pnl_cents` (cash+realized, no per-lot detail) | equities Alpaca / copy residual + the realized **seed** |
| `mtm` | `record_mtm` | `realized_pnl_cents` = that session's daily variation | `LedgerMtmSubscriber` (futures) |

Every append carries an `idempotency_key` and the table has
`UNIQUE(domain, account, idempotency_key)` with `INSERT … ON CONFLICT DO
NOTHING`. Settlement replays, mirror calls, and crash double-fires are all
no-ops — the single guard whose absence was the audit's root cause.

`account` ('paper' vs 'live') keeps the paper and live books for one domain from
colliding on the unique key (ADR-013 A1).

## Seed with the realized baseline

A JSON checkpoint retains only the **open** FIFO lots — closed lots are gone. So
seeding a book's current state at soak start emits the open lots as `fill`
events **plus one `adjustment`** that baselines the tracker's accumulated
realized (`seed_realized_baseline` → `seed_events_from_tracker`).

**Why the baseline is load-bearing.** The tracker invariant
`cash + open_cost − realized == initial` is fee-independent. An open-positions-only
seed therefore folds to a book that is off by exactly `−realized` on **both** the
cash and realized deltas — and a freshly-seeded book would fail the
`--require-all` cutover gate by that margin. The single realized `adjustment`
(folded via `record_adjustment`, which moves cash AND realized together) supplies
that residual, so the fold reproduces the tracker's cash and realized exactly.

Seed helpers (all idempotent — one stable key per `(domain, account)`, so
re-seeding is a no-op and the baseline is frozen at first seed; forward closes
append their own events on top):

| Helper | Use for |
|---|---|
| `seed_events_from_tracker` | a book WITH a `PnLTracker` checkpoint (open lots + realized baseline). |
| `seed_realized_baseline` | a residual book that persists only a realized total (equities Alpaca, copy) — no FIFO lots to seed. Returns `[]` when realized is 0. |
| `seed_genesis_marker` | a **non-excluded** book at true zero-state (no open positions, no realized) that would otherwise seed nothing. Emits one `record_adjustment(0)` no-op so the log is non-empty and the `--require-all` gate can't mistake "zero-state" for "un-instrumented". Do NOT use for an excluded book. |

## MTM producers

Most books realize via FIFO open/close fills or binary 100/0 settlement. The
**futures** book is the exception: it realizes via daily **variation margin**, a
running cumulative rather than a discrete settle. The `mtm` event type +
`multiplier` column exist so this book is representable in the same schema.

`LedgerMtmSubscriber` (`paper_ledger_mtm.py`) is a `SettlementBus` subscriber
registered in `factory.build_settlement_bus` for the futures domain. On each
`MarkToMarketEvent` it appends one `mtm` event whose `realized_pnl_cents` is that
session's daily P&L delta, keyed
`mtm|{instrument_id}|{settlement_date}` (idempotent at the instrument ×
settlement-date grain — a re-publish of the same session's mark is a no-op). The
fold sums those deltas back to the cumulative via `record_mtm`.

**Status: ready-but-dormant on the live path.** The upstream
`MarkToMarketSettler` is only driven from backtests today; today's paper futures
book (`sibyl-paper-futures.service` → LiveTrader) realizes through
`record_fill` + `settle_contract` and is already covered by the phase-2
fill/settlement producers. The `mtm` producer starts logging the moment
daily-MTM futures accounting goes live — no code change needed, and like every
producer it is gated on `SIBYL_PAPER_LEDGER_SHADOW=1` and fail-soft.

## The three-way assertion (fold ↔ snapshot ↔ broker)

`scripts/paper_ledger_soak.py` is the reconcile-assert. For each book it:

1. **Fold ↔ snapshot** — folds the log and compares to the live checkpoint:
   `fold_matches_tracker` (cash + realized deltas vs `data/paper_<domain>_state.json`)
   for FIFO books, or `fold_realized_matches` (realized-to-realized) for residual
   books that persist only a realized total (equities Alpaca / copy).
2. **Snapshot ↔ broker** — reads the latest `daily_reconcile` verdict from
   `data/reconciliation/<target>/_history.jsonl` (`_broker_leg`). Only
   broker-backed books have a target (`equities` → `equities_alpaca`); paper-only
   books have no broker leg.

A book is `ok` only if the fold leg matches **and** the broker leg is clean —
the full three-way assert, reusing the existing broker I/O rather than
duplicating it. On drift it fires a `WebhookNotifier` alert and exits non-zero.

Run it:

```bash
# Check every book against its live checkpoint (default tolerance 5¢)
uv run python scripts/paper_ledger_soak.py

# Tighter tolerance, JSON output, no webhook (CI / ad-hoc)
uv run python scripts/paper_ledger_soak.py --tolerance 1 --json --no-webhook
```

**Vacuous-soak guard.** A book with an empty log folds to `(True, {skipped})` —
a vacuous pass. If EVERY book is skipped, the soak reports `health: yellow` and
warns loudly, so "shadow producer off" is never silently green.

### Reading a mismatch

A non-zero `cash_delta_cents` / `realized_delta_cents` means an event the live
path applied was never appended to the log (an un-instrumented mutation site) or
vice-versa. The fix is to find that site and add its producer — **not** to widen
the tolerance. The JSON detail carries `fold_cash_cents` / `live_cash_cents` /
`fold_realized_cents` / `live_realized_cents` to localize the gap.

## Soak exclusions

Some books have **no money to reconcile**, so an empty log is expected, not a
blocker. These are excluded from the `--require-all` cutover gate
(`_DEFAULT_EXCLUDED` in the soak):

| Book | Why excluded |
|---|---|
| `harvester` | stale — the `EdgeHarvester` standalone loop has no running service. |
| `weather_fx` | signal-only — the ForecastEx book emits signals but executes no trades (realized always 0, no positions), so there is nothing to fold. |

Add more for a given run with `--exclude domain[,domain...]`. Every **other**
book either flows through LiveTrader (fill/settlement producers) or has a
residual `adjustment` producer (equities, copy), so its log should be non-empty
once the shadow flag has been on through some activity.

The phase-3 scope-outs that are **not** soak-excluded but are documented as
non-producers in ADR-013 §3 (they would double-count the canonical tracker):
`copy_pnl_state.json` (kill-switch latch), `mtm_settler._cumulative_pnl`
(backtest-only), `validator_outcomes.jsonl` (derived read-model),
`options_position_tracker` (unrealized-only monitoring projection).

## Cutover gate (do NOT flip casually)

Cutover (`SIBYL_PAPER_LEDGER_CANONICAL=1`, ADR-013 phase 5) makes
`reconcile_on_boot` fold the log at boot and let it **win** over the checkpoint
on disagreement. It is gated on a clean run of the one-time pre-cutover assert:

```bash
# Run IMMEDIATELY before flipping SIBYL_PAPER_LEDGER_CANONICAL=1.
# Treats a skipped (empty-log) book as a FAILURE — cutover can't proceed on a
# partial log. Excluded books (above) stay exempt.
uv run python scripts/paper_ledger_soak.py --require-all
```

`reconcile_on_boot` carries a **completeness guard**: if the fold's realized is
materially LOWER than the checkpoint's, the log is presumptively partial/seeded
(a seed captures open positions, not closed history), so the checkpoint is kept
rather than clobbered — cutover must never destroy valid realized history.
Default (flag unset) is a strict no-op; fail-soft to the checkpoint on any
error. Cutover activation remains an operator decision.

## Deploy / operate

The soak runs as a **user-scope** systemd unit on gmk:

```bash
# Sync user units after a code/unit change, then check status
scripts/sync_user_units.sh
systemctl --user status sibyl-paper-ledger-soak.timer
journalctl --user -u sibyl-paper-ledger-soak.service -n 50

# Manual one-shot
systemctl --user start sibyl-paper-ledger-soak.service
```

The timer fires daily at **11:30 UTC** (≈06:30 ET) — after overnight settlements
have folded into the checkpoints but before the cash-open rebalance, so the fold
compares a quiet book. `Persistent=true` fires on user-manager boot if missed.
The service refuses to run from a stray cwd (zombie guard) and is a no-op
("skipped", safe) for any domain whose log is empty — so it is safe to enable
**before** `SIBYL_PAPER_LEDGER_SHADOW=1` is set on the traders.

## Enable / disable the shadow producer

```bash
# Turn the shadow ledger ON for a trader (writes events; still no authority)
# Set in the trader's EnvironmentFile (/etc/sibyl/env or the unit's env), restart.
SIBYL_PAPER_LEDGER_SHADOW=1

# Disable: unset the var and restart. The log stops growing; the soak goes
# back to "skipped". No cleanup needed — append-only, idempotent.
```

## Revisit triggers (from ADR-013)

- The shadow fold disagrees with the live `PnLTracker` by > tolerance for any
  domain → investigate before proceeding (likely an un-instrumented mutation
  site).
- A new money-bearing store appears that is neither a log producer nor a
  labelled projection → a regression of the core invariant; pin it with a CI
  test ("no new independent money tally").

## Related

- [ADR-013: Canonical Paper-Trading Ledger](../adr/013-canonical-paper-ledger.md)
  — the full decision, phased rollout, and store inventory.
- `docs/audits/2026-05-30-paper-pnl-source-of-truth.md` — the originating audit.
- `src/sibyl/learning/paper_ledger.py`, `paper_ledger_mtm.py` — implementation.
- `scripts/paper_ledger_soak.py` — the reconcile-assert.
