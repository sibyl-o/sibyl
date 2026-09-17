# Settlement evidence through durable delivery

Follow-up to the durable delivery draft, base
`7cf9140f7452909a2f1c9c96323376e168e5d645`. Physical weather/economics source
producers depend on #2233/#2236. The shared optional SettlementEvent fields,
PG/JSON replay fields, prediction target writes and realized-source ledger writes
were copied consistently from their composed canonical definitions. Migration 068
already exists in this base; no migration was run.

## Before and after

The durable position helper and forecast branch previously omitted supplied
weather target/source fields. A restarted delivery could therefore retain the
scalar while losing the evidence that explains it. Completion also accepted a
binary-settled ledger row whose supplied source was missing or conflicting.

Position events now carry the prediction's recorded weather target and the
settlement batch's realized source. Ledger identity recovery preserves a recorded
target after the signal registry is lost. Forecast events carry the ledger
identity's target and batch source; their durable adapter passes source to the
backfill. Legacy batches without `provenance` and absent optional fields remain
compatible. Explicit empty dictionaries remain supplied evidence, not NULL.

The local journal compares supplied source and target along with outcome/P&L/
scalar on repeated admission of the same identity. Conflicts raise and preserve
the original record. Local and PG replay preserve both fields.

Measurement completion checks every matched row for settlement, binary outcome
and all supplied scalar/target/source evidence. Position completion rereads proof
even when the in-memory seen set or UPDATE would previously have acknowledged it.
Missing/conflicting evidence remains pending and blocks the later scorer target;
this follow-up does not overwrite historical missing/conflicting scalar evidence.
Unattributable position events carrying target/source proof remain pending rather
than using the legacy proof-free counted skip.

## Evidence and limits

- Red tests first failed on missing event fields; after canonical field wiring,
  tests reproduced admission conflicts being ignored, missing proof in producer
  events, and receipts accepting mismatched evidence. A separate red test showed
  crash identity recovery dropping the recorded target.
- Focused final command covers `test_durable_settlement_proof.py`, the existing
  alpha ledger/durable bus/PG bus unit modules, and three explicit producer proof
  tests: **183 passed, 4 skipped** in 8.95 seconds. Raw log:
  `/private/tmp/settlement-proof-focused-final.log`.
- Four tests execute actual ledger UPDATE statements against temporary SQLite,
  reopen the ledger and journal, and replay after a simulated missing journal
  receipt. The PostgreSQL updating CTE is adapted for SQLite and JSONB decoding
  is modeled; these tests prove binding/commit/restart behavior, **not** PG SQL
  execution or isolation. No existing database was contacted.
- Ruff passed; mypy passed all five changed source files, raw log
  `/private/tmp/settlement-proof-mypy.log`. Root owns the full gate in the composed
  tree containing the #2255 temporary-IPC test seal; no broad old-base rerun here.

Transport does not declare a target/source pair physically compatible. When the
batch's observed source disagrees with the prediction target, both original
facts remain intact; a regression proves the source is never rewritten into the
expected station. Root's domain/scorer admission must reject an incompatible pair.
The optional batch target is not substituted for a missing historical prediction
target. Persisted evidence matching is distinct from physical eligibility.

Callback delivery remains at least once. Ledger effects and journal receipts are
separate transactions; this follow-up makes completion evidence explicit, not
global exactly-once effects. Broader generic callback idempotency is recorded in
the separate read-only audit `/private/tmp/durable-subscriber-effects-readonly-audit.md`.
