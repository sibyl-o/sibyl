# Runbook: MESM26 cross-domain contamination cleanup (ADR-013)

## Symptom

`sibyl-paper-ledger-soak.service` fails deterministically. A futures contract
`MESM26` (CME Micro E-mini S&P, Jun-2026) is a stuck open position in several
**non-futures** PnLTracker checkpoints (`data/paper_*_state.json`), each holding
`{side: buy, qty: 2, fills_fifo: [[50,2]], mark: 50}`. The per-domain
`paper_ledger_events` fold can't reproduce a lot tagged `futures`/`unknown` that
sits in a non-futures checkpoint → ~$1 residual → red soak → blocks the
`SIBYL_PAPER_LEDGER_CANONICAL` cutover.

## Relationship to issue #771 / PR #772

Issue #771 was closed green by PR #772 (`reseed_events` + `scripts/paper_ledger_reseed.py`),
which **reseeded each drifted shadow log to match its checkpoint** — treating the
MESM26 lot as a legitimate "tiny open position the log never captured." That made
the soak green but **baked the contamination into both the checkpoint and the
reseeded log**. This runbook is the corrective follow-up: MESM26 is a *futures*
contract that no equities/mlb/… strategy can emit, priced at the 50¢ unknown-
contract default — it does not belong in those books. We excise it from the
checkpoints, delete the stale rows, then **re-run #772's reseed** so the cleaned
checkpoint and log agree and the soak stays green.

## Root cause + what the code fix does

No futures strategy is wired into the equities/mlb/nhl/weather/economics
LiveTraders (verified: `create_strategy` builds TSMOM only for the futures
domain; `EquityIndexBetaHedge`/`PortfolioOrchestrator` are unwired;
`DirectionalStrategy.generate_cycle_signals` returns `[]`). The identical lot
across books points to a **one-time propagation**, not live trading.

The shipped code fix prevents recurrence regardless of the exact source:
- **Foreign-contract guard** (`LiveTrader._foreign_contract_blocked`): a signal
  whose contract resolves to no registered domain (`_resolve_ledger_domain` →
  `"unknown"`) is dropped before the executor/PnLTracker. In the futures trader
  MES resolves to `futures` (registered) and is **not** blocked; in a non-futures
  trader it resolves to `unknown` and **is** blocked. Escape hatch:
  `SIBYL_DISABLE_FOREIGN_CONTRACT_GUARD=1`.
- **MES→futures resolver** (`ticker_domain_resolver`): legit futures fills tag
  `futures`, never `unknown`.
- **Structlog leak fix**: `contract_id` no longer bleeds across log lines (the
  source of the misleading "tens of thousands of MESM26 journal lines").

Run the cleanup **after** the code fix deploys so the injector can't re-inject.

## Step 1 — Pin the one-time source (close the loop)

Record what actually wrote the lot before deleting the evidence:

```bash
# The fill events themselves (note timestamps, host, created_by):
psql "$SIBYL_DB_URL" -c \
  "SELECT occurred_at, domain, account, event_type, side, quantity, price_cents
     FROM paper_ledger_events
    WHERE contract_id='MESM26' ORDER BY occurred_at;"

# Each contaminated unit's journal AROUND those fill timestamps — grep for the
# ORDER SUBMIT / paper_place, NOT the leaked contract_id field (the structlog
# leak mislabels unrelated orders; ignore the raw "MESM26" line counts):
journalctl --user -u sibyl-paper-mlb --since '2026-06-04' --until '2026-06-05' \
  | grep -iE 'paper_place|submit_signal|order' | head

# Provenance of the abandoned prior cleanup:
ls -la data/*.bak-mesm26* 2>/dev/null
```

Likely candidates to confirm/exclude: a manual checkpoint copy, a seed/migration
that propagated one book's lot, or a transient multi-domain config that briefly
listed MES. Write the finding into the session log / the tracking issue.

## Step 2 — Resolve the double-unit drift

Some books (mlb, equities, futures) run BOTH a user-scope and a system-scope
unit (`feedback_double_fire_unit_drift` / `feedback_systemd_cross_scope_triggering`);
`data/paper_mlb_state.json` is root-owned. Pick **one** scope per book and disable
the other, then fix ownership, so a surviving system-scope service can't re-write
the cleaned checkpoint:

```bash
systemctl --user list-units 'sibyl-paper-*'
systemctl list-units 'sibyl-paper-*'          # system scope
sudo chown "$USER":"$USER" data/paper_mlb_state.json
```

## Step 3 — Stop services, repair checkpoints, delete stale rows

```bash
# Stop every affected paper trader (both scopes as needed).
systemctl --user stop sibyl-paper-equities sibyl-paper-equities-30d \
  sibyl-paper-equities-60d sibyl-paper-equities-90d sibyl-paper-equities-120d \
  sibyl-paper-equities-250d sibyl-paper-mlb sibyl-paper-nhl \
  sibyl-paper-weather sibyl-paper-economics

# Preview, then apply (backs up each file to .bak-mesm26-YYYYMMDD, verifies the
# invariant on reload):
uv run python scripts/repair_mesm26_contamination.py --dry-run
uv run python scripts/repair_mesm26_contamination.py

# Delete ALL MESM26 rows from the contaminated non-futures books. #772 already
# reseeded these logs to include the MES lot, so a domain='unknown' filter is no
# longer sufficient — drop every MES row in the non-futures domains. (The legit
# futures book's row under domain='futures' is left intact.)
psql "$SIBYL_DB_URL" -c \
  "DELETE FROM paper_ledger_events
     WHERE contract_id='MESM26' AND domain <> 'futures';"
```

`data/paper_futures_state.json` is handled **separately** — its MES is the legit
futures book, but priced at the stub 50¢. Decide keep-vs-reset with the futures
owner; the repair script does not touch it unless you pass it explicitly.

## Step 4 — Re-reseed the cleaned books (via #772's tool)

The empty-log seed (`paper_ledger_seed.py`) only seeds EMPTY logs; after Step 3
the logs are non-empty (minus the deleted MES rows), so use #772's reseed tool,
which atomically clears + re-seeds from the now-cleaned checkpoint behind a
fold-verify gate:

```bash
# Dry-run first (expect Δcash=0 Δreal=0, 0 refused for every book):
uv run python scripts/paper_ledger_reseed.py --all
# Apply:
uv run python scripts/paper_ledger_reseed.py --all --execute
```

## Step 5 — Verify green and confirm no recurrence

```bash
uv run python scripts/paper_ledger_soak.py --tolerance 5
# Expect every book 'ok', including the new equities_value_* residual books.

# Restart services, then confirm NO new MESM26 fill appears (the guard working):
systemctl --user start sibyl-paper-mlb   # ...and the rest
sleep 120
psql "$SIBYL_DB_URL" -c \
  "SELECT count(*) FROM paper_ledger_events
    WHERE contract_id='MESM26' AND occurred_at > now() - interval '5 min';"
# Expect 0. Also tail a journal for 'Blocking foreign contract' if any foreign
# signal is generated.
```

A green soak here unblocks the ADR-013 canonical cutover
(`SIBYL_PAPER_LEDGER_CANONICAL`).

## Notes

- Trackers are **paper-only** — no live-capital impact.
- The repair is idempotent: re-running on already-clean checkpoints is a no-op.
- If a legitimate single-domain contract ever resolves to `unknown` and the guard
  blocks it, add its prefix to `ticker_domain_resolver._PREFIX_DOMAIN` (or set
  `SIBYL_DISABLE_FOREIGN_CONTRACT_GUARD=1` as a stopgap) and file a fix.
