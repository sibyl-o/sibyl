# Positions Ledger

The single canonical answer to **"where am I?"** across every domain and broker.
One Postgres table — `positions_ledger` (schema in migration `014`) — holds one
row per `(account, contract_id, side)`. Everything in this package either writes
to, reads from, or reasons about that table.

```
local writers (paper traders, trade emitter)           broker reconcilers
        │  local_qty / local_basis_cents                       │  broker_qty / broker_basis_cents
        ▼                                                       ▼
┌───────────────────────────────────────────────────────────────────────┐
│                          positions_ledger                              │
│  (account, contract_id, side) → local_* | broker_* | mark_cents | …    │
│  drift_qty / drift_cents  =  GENERATED (broker − local, COALESCE)      │
└───────────────────────────────────────────────────────────────────────┘
        │                                                       │
        ▼                                                       ▼
   DriftEvaluator (policy → breaches)                  dashboard / rollups
```

The core idea is a **local/broker split**:

- `local_*` columns are *what Sibyl thinks it holds* — written by paper-trader
  scripts and the trade emitter.
- `broker_*` columns are *what the venue reports* — written **only** by the
  per-broker reconcilers in `reconcilers/`.
- `drift_qty` / `drift_cents` are `STORED GENERATED` columns: the database
  computes `broker − local` (COALESCE-ing `broker_*` back to `local_*` while
  the broker side is still NULL, so an un-reconciled row reads as zero drift).
  Drift detection is therefore structural, not recomputed in Python.

`account` is what distinguishes paper from live for the same domain — e.g.
`"paper:equities"` vs `"live:equities-alpaca"`.

## `ledger.py` — `PositionsLedger`

A thin CRUD wrapper around the table. No business logic; just typed reads/writes.

### Writes

| Method | Writer | Touches | Notes |
|--------|--------|---------|-------|
| `upsert(...)` | local writers | `local_*`, `version`, `extras` | INSERT … ON CONFLICT DO UPDATE. `extras` is JSONB-**merged** (`||`), not replaced, so brokers can carry overflow without clobbering each other. |
| `apply_broker_truth(...)` | reconcilers | `broker_*` | Returns `True` iff a matching row existed; `False` means the broker reports a position Sibyl has no record of (reconciler then upserts a synthetic local row). |
| `apply_mark(...)` | reconcilers | `mark_cents`, `mark_ts` | Per-unit mid, refreshed independently of qty/basis (migration `029`). Fail-soft: a reconciler that can't price simply doesn't call this, leaving the row unmarked (NULL) rather than fabricating a value. |
| `close(...)` | local writers | `local_qty=0` | Convenience zero-out; keeps the row as history so drift still fires if the broker hasn't acknowledged the close. |

#### Optimistic concurrency — `upsert(expected_version=…)`

`version` increments on every upsert and exists for compare-and-set writes.

- **Default path** (`expected_version=None`): `upsert` returns the new `version`
  as a plain `int`. All existing callers are unchanged.
- **CAS path** (`expected_version=<int>`): the UPDATE is gated on
  `version = expected_version`, so a write racing another writer matches no rows
  and becomes a no-op instead of silently clobbering. Returns
  `(cas_ok, version)`: `(True, new_version)` on success, or
  `(False, current_version)` if the version had already moved on (`-1` if the
  row vanished). A CAS write to a *non-existent* row still inserts (nothing to
  lose) and reports success.

### Reads

- `get(account, contract_id, side)` → a single `Position` or `None`.
- `snapshot(domain=…, account=…, open_only=True)` → list of `Position`.
  `open_only` (default) excludes rows where both `local_qty` and `broker_qty`
  are zero (closed positions kept as history).
- `drift_rows(threshold_qty=0, threshold_cents=0)` → rows whose drift exceeds a
  threshold, ordered by magnitude. Backed by a partial index on non-zero drift,
  so it is `O(breaches)` not `O(positions)`.

### `Position` dataclass + mark-to-market

`Position.from_row` deserializes a SELECT; `to_dict` produces JSON-safe API
output and **derives** the money fields from the mark:

```
long  (BUY, LONG, YES, NO):  market_value = mark × qty    unrealized = mark × qty − basis
short (SELL, SHORT):         market_value = −mark × qty   unrealized = basis − mark × qty
```

A short row stores a positive `local_qty` and a positive `local_basis_cents`
(the credit received); the sign is in `side` (`SHORT_SIDES`, #2509). nav.py uses
the same two functions (`position_value_cents`, `position_unrealized_cents`).

Both are `None` when the row is unmarked, so the dashboard renders `—` instead
of a fabricated value (dashboard audit C1).

> **Prices are in cents.** No floats for money — `local_basis_cents`,
> `mark_cents`, `drift_cents` are all integer cents.

## `reconcilers/` — broker truth

A `Reconciler` (`base.py`) is the **only legitimate writer of `broker_*`**. Each
subclass sets a `name` and implements `reconcile() -> ReconcilerResult`. The
contract: **never raise on broker/network/credential failure** — accumulate
errors in `ReconcilerResult.errors` and return, so a scheduled runner can keep
going. `ReconcilerResult` tracks `rows_seen / updated / inserted / orphaned`,
`errors`, and timing (`duration_s`, `ok`).

| Reconciler | `name` | Default account | Broker truth source | Domain routing |
|------------|--------|-----------------|---------------------|----------------|
| `AlpacaReconciler` | `alpaca` | `live:equities-alpaca` or `broker-paper:equities-alpaca`, derived from `AlpacaClient.is_paper` (fail-safe to `broker-paper:` — 2026-07-17 RC-1) | `AlpacaClient.get_positions()` | `pos.domain` from Alpaca `asset_class` (`us_equity`→equities, `us_option`→options, `crypto`→crypto) |
| `IbkrReconciler` | `ibkr` | `live:ibkr` | `IBKRClient.get_positions()` | `pos.domain` from `parse_position_data` (STK→equities, OPT@FORECASTX→economics, OPT→equities, FUT→crypto) |
| `KalshiReconciler` | `kalshi` | `live:kalshi` | `KalshiClient.get_positions()` | ticker-prefix classifier (`KXCPI…`→economics, `KXBTC…`→crypto, `KXHIGHTEMP…`→weather), falling back to `schemas._infer_domain` for sports, then `"other"` |
| `PublicReconciler` | `public` | `live:public` | `PublicClient.get_positions()` | `pos.domain` from the SDK asset type |
| `PaperStateReconciler` | `paper-state` | `paper:<domain>` | `data/paper_<domain>_state.json` on disk | filename → domain map |

Shared mechanics across the live reconcilers:

- **Lazy client build** — the broker SDK (`httpx`/`ib_async`/Public SDK) is
  imported inside `_get_client()`, so importing a reconciler doesn't drag the
  SDK into unrelated modules. Tests inject a `MagicMock` client instead.
- **Legacy-prefix adoption (Alpaca, 2026-07-17 RC-1)** — because writes target
  the composite keys `(account, contract_id, side)` / `(account, broker)`, rows
  written under the OTHER realness prefix would be frozen forever after a
  prefix flip (and `nav.py`'s `live:` fold would keep counting stale paper rows
  as real capital). `AlpacaReconciler.reconcile()` therefore starts with an
  idempotent `reassign_account` pass on both ledgers: rows under the other
  canonical label are re-keyed to the current one; collisions are **closed
  (zeroed), never merged**; steady state is silent. A custom `account=`
  override opts out.
- **Multiplier-correct basis** — `basis_cents = avg_entry_cents × qty ×
  multiplier`, where the contract multiplier is ×100 for options, ×1 for
  equities/crypto, family-specific for futures (audit H10 / IBKR G7). Without
  this an option's basis would be understated 100×.
- **Both halves on first write** — they `upsert` the `local_*` columns *and*
  `apply_broker_truth`, because before the trade emitter writes `local_*`
  directly (a planned follow-up) the reconciler is the only writer of either
  half. `apply_broker_truth` returning `False` ⇒ counted as `rows_inserted`.
- **Rows absent at the broker (#2508; Public and Alpaca)** — after a COMPLETE
  snapshot (the fetch and every row's write succeeded) the account's open rows,
  read BEFORE the fetch, that the broker omitted are listed in
  `ReconcilerResult.absent` and counted in `rows_orphaned`. The fetch is one
  `PositionsSnapshot` (`get_positions_snapshot`): a holding the int-quantity parse
  drops (a sub-share remainder, `0 < |qty| < 1`) is in `dropped`, counts as HELD
  and leaves its row as it is; a position listed at quantity 0 is in `flat` and is
  not a holding. Alpaca's snapshot also carries `holdings`, every holding as Alpaca
  reports it (its own qty, the int kept, its own `market_value` in Alpaca's own sign,
  None when absent), dropped ones included, for the doctor's identity (#2509 round
  3). A position whose `side` is not long or short (any case) fails the whole read,
  so the run records an error and writes no row. `AbsentPolicy` (set per run by `scripts/positions_reconcile.py`)
  decides the rest: `--dry-run` writes NOTHING to the ledger (round 2: it used to
  refresh the reported rows): Public and Alpaca count what they would update or
  insert, list what would close or hold, skip the Alpaca legacy adoption and say
  when legacy rows await it; the paper, Kalshi and IBKR reconcilers cannot run
  read-only (`Reconciler.dry_run_read_only`), so a dry run skips them. Unarmed
  (the default) stamps `extras.absent_at_broker` and keeps the quantity (the
  Positions hero shows "N ABSENT AT BROKER"); `SIBYL_RECONCILE_CLOSE_ABSENT=1`
  closes them in place with ONE statement (`PositionsLedger.close_absent`: both
  qtys and bases 0, the pre-close values in the stamp, marks untouched, never
  deleted). An EMPTY snapshot closes nothing unless `--confirm-empty
  <account>=<N>` names the account with N = its open rows (its stamp reason is
  `refused_empty_snapshot`, and the hero says "broker returned 0 positions; close
  refused"). The bulk limit is ROLLING: an account's absent closes within 24 h
  (`closed_at`, the time of the close, read by
  `PositionsLedger.absent_close_times`) plus this run's stay within `max(3, 25%)` of
  the rows open at the window's start (those closes plus the open rows whose
  `created_at` is not inside it), or nothing closes (stamped `held: bulk`), unless
  `--confirm-bulk <account>=<N>` names the account and the run finds exactly N
  absent (any other count holds them all, `held: confirm_mismatch`). The dry run
  prints the exact confirmation to pass. Every
  stamp and close is a compare-and-set on the row's `version` as read before the
  fetch, so a row a concurrent run confirmed or created is never closed on an
  older answer (`skipped_changed`). A row the broker reports again reopens and
  its stamp is cleared. The Alpaca adoption's scar DELETE never removes a row
  carrying a non-null `absent_at_broker` stamp, and runs only when the legacy
  label holds rows; an OPEN legacy row whose target row carries a stamp is never
  collision-closed: the key is held, both rows unchanged, with an ERROR naming
  both ids every run until the operator resolves it; each held pair is also a run
  error (exit 1, the webhook), so that run's absent pass judges nothing. The
  `positions_vs_broker` doctor probe checks the result against one fresh fetch per
  account.
- **The cash row (#2509)** — `cash_balances()` gives the broker's CASH (Alpaca's
  `cash`, never its `equity`, which already holds the positions nav.py adds).
  `AlpacaClient.get_account` refuses a body without a finite `cash` and `equity`,
  and a read that fails or is refused raises `CashReadError` naming the account:
  the script's cash pass writes nothing for it (the last good row stays, never a
  fabricated 0), lists it in the summary's `cash_unreadable` and counts it as a
  run error (exit 1). The probe compares the stored row with a fresh read's cash
  (WARN at most).
- **Fail-soft marks** — `apply_mark` is called only when a price is available.
  `KalshiReconciler` is special: it fetches positions *and* their marks in **one
  event loop** (the client holds a persistent `AsyncClient` bound to that loop,
  so a second `asyncio.run` would hit a closed loop) and converts the YES mid to
  a NO mark via `100 − yes_mid`.

### `PaperStateReconciler` specifics

Paper accounts have no external broker — the per-domain
`data/paper_<domain>_state.json` file written by the paper trader **is** the
source of truth. So it writes both `local_*` and `broker_*` (drift is 0 by
construction). It recognizes a fixed filename→domain map (equities, crypto,
economics, nhl, mlb, vrp, weather); auxiliary/dormant `paper_*_state.json` files
(copy_trader, harvester, mm_economics) are skipped. Parsing is defensive: bad
sides, negative/missing quantities are skipped; basis is summed from the
`fills_fifo` FIFO list. `broker_reconciled_ts` and `mark_ts` are the state
file's own last write (its mtime, read before the file), not the job's run
time, so a dead book's frozen file reads as stale (#2508, positions-04).

## `drift.py` — `DriftEvaluator`

Reads drift rows from the ledger, applies a **per-account policy**, and returns
the rows that breach. The ledger decides *what the drift is*; this module decides
*which drift is acceptable noise vs. worth a halt*.

```python
DriftEvaluator(policy=DEFAULT_POLICY).evaluate() -> DriftReport
```

- **Policy** is `dict[account_pattern, DriftThresholds]` where each threshold is
  a `qty_pct` and a `cents_pct`. Patterns are matched **longest-prefix-first**;
  `*` is a literal wildcard suffix; an exact match always wins. No match ⇒
  zero-tolerance default. The shipped `DEFAULT_POLICY` is zero-tolerance for
  `paper:*` and `live:kalshi`, and 5%/5% for `live:equities-alpaca` **and**
  `broker-paper:equities-alpaca` (both labels the realness-derived Alpaca
  resolver can produce — same broker API, same rounding noise). (Tune in
  config — don't edit the module constant for live deploys.)
- **Qty and cents breach independently** — a position can trip on qty alone,
  cents alone, or both. `_exceeds` compares `|drift|` against `pct × max(base, 1)`.
- **Absolute cents floor** (`ABSOLUTE_CENTS_FLOOR = 50`): drifts where both the
  value and the base are ≤ 50¢ are tolerated regardless of percentage — rounding
  noise on 1¢ contracts would otherwise trip false positives constantly. The
  floor applies to cents only, never qty (a 1-share drift on 10 shares is 10% and
  *should* breach).
- **Output**: `DriftReport` (counts + `has_breach`) carrying a list of `Breach`,
  each recording the offending `Position`, the evaluated `DriftThresholds`, which
  side(s) tripped, and human-readable `reasons`. Both `Breach` and `DriftReport`
  serialize via `to_dict` for the dashboard/halt rule.

## Also in this package

These sit alongside the ledger but are outside the core ledger/reconcile/drift
loop (documented here for orientation):

- `trade_recorder.py` — write-side wrapper around the `trades` table
  (`record_fill` / `mark_settled`) for per-fill attribution.
- `attribution.py` — read-side grouped-aggregate queries over `trades`
  (PnL by lesson / regime / strategy / decision-path / feature-quintile).
- `regime.py` — `RegimeTagger`, stable short labels for the trading-time context.

## Schema migrations

| Migration | Change |
|-----------|--------|
| `014` | Creates `positions_ledger` (+ generated drift columns, partial drift index). |
| `016` | Adds `ibkr` to the broker CHECK constraint. |
| `029` | Adds `mark_cents` / `mark_ts` for mark-to-market. |
| `030` | Adds `public` to the broker CHECK constraint. |

`VALID_BROKERS` / `VALID_SIDES` in `ledger.py` mirror the DB CHECK constraints —
keep them in sync when a migration widens either set.
