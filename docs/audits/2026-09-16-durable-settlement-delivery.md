# Durable factory settlement delivery

Base: draft #2237, `ed809d873e1d61c1a815e43361d087ca239aa4ce`.
Migration068 is the byte-identical nullable provenance prerequisite shared with
#2233/#2236; migration069 descends068, so composition has one Alembic head.

## Reproduced loss

A PgEventBus measurement subscriber raising `RuntimeError` returns normally from
publication with no file on disk. Factory subscribers had no stable identities;
PG publication returned after local dispatch even when PG was unavailable.
Four initial real-filesystem tests failed before the new journal existed.
Further red tests covered missing PG delegation, swallowed measurement/ledger
failure receipts, missing FIFO preview, and publication-time-based replay keys.

## Implemented boundary

- Factory buses commit events, ordered channel-specific targets, and PG outbox
  state in one SQLite FULL-synchronous transaction before returning a durable
  admission receipt. File ownership is exclusive across processes. Admission
  failure raises; no consumer runs first. Completed receipts remain in the journal.
- Every factory registration and the trader's validator recorder has an explicit
  role ID. Default scope includes domain set, installation, paper/live mode,
  exchange, strategy and checkpoint. Scope hashes separate journal filenames.
  `SIBYL_SETTLEMENT_SCOPE` is an explicit operator override;
  `SIBYL_SETTLEMENT_STATE_DIR` selects journal storage. Changing scope does not
  migrate old work automatically.
- One background drainer dispatches targeted work; exceptions or explicit false
  completion remain pending without exhaustion. Unknown targets remain pending.
  Earlier failed targets block later targets of the same event, preserving
  ledger-before-scoreboard ordering. Bounded scans rotate so a failed first batch
  cannot permanently hide later events.
- Position producers preview exact FIFO P&L and commit the event before removing
  the position. Admission failure leaves money, signal and position unchanged.
  Forecast producers commit the backfill intent first; the measurement ledger
  adapter completes idempotent backfill after restart, then scoreboard computes.
  No volatile scoreboard queue acknowledges unfinished work.
- Keys use scope/channel/domain/contract/prediction/model/version/open-time, so a
  checkpoint replay's new publication clock does not mint another delivery.
  Conflicting outcome/P&L/scalar values refuse replacement of existing evidence.
- The scoped PG relay retries initial/later outages, flushes the durable outbox
  through migration069's unique event key, and admits remote events with their
  explicit original target IDs. It scans in 500-row pages without time cut-offs
  and starts each pass at zero; durable inbox dedup avoids replay effects while
  this approach recovers lower sequence IDs committed after higher IDs.
  Durable factory buses never start the legacy unscoped 24-hour replay receiver.
- Anonymous JSONL stays byte-for-byte intact. Offline mapping requires exact
  one-based line/channel/target triples; no Python class-name inference.

## Evidence

Focused tests exercise actual factory admission and dispatch, verifying that
publication persists pending work before scoring runs. Regression coverage also
includes exclusive process ownership, retained unknown targets, callback failure,
outbox retry, and producer admission failure preserving the position.

A hermetic integration test initializes a new temporary PostgreSQL cluster with
only a Unix socket, creates a minimal empty `sibyl_events`, applies migration069's
DDL there, and verifies unique outbox retry after a lost local acknowledgment,
scope exclusion, and a lower-ID transaction committed after the higher ID was
already consumed. A second test exercises the actual cache query and freshness
semantics. Both passed in 3.66 seconds; the temporary cluster is stopped/deleted.
No existing database, production migration, operational replay, service,
deployment, training or promotion was used.

## Remaining effect-level work — do not call this exactly-once

SQLite admission and callback receipts do not transactionally commit subscriber
side effects. A crash after an effect but before receipt can repeat that callback.
The money checkpoint and journal are separate transactions; this change does not
claim to reconcile money or make checkpoint replay exactly-once.

Only ledger and scoreboard have explicit effect-completion adapters here.
Existing fail-soft consumers can still return success after swallowing errors:
model-tracker persistence, calibration trackers, domain Bayesian/refit triggers,
anomaly/research queue writes, lessons writeback, correlation/drift state,
execution-quality triggers and selectors require separate effect-level receipt
and idempotency reviews. Their original callback return is currently their
receipt boundary. Model changes within a book also require explicit consumer
versioning rather than applying historic updates to a new model silently.
This is an enumerated follow-up, not a closed audit finding.

The journal has no automatic retention/compaction; receipts and malformed/
unmapped evidence are retained. PG scanning trades increasing history-scan cost
for correctness; no unsafe high-water cursor is advertised. PG retention must
preserve rows until all intended consumers have durable admission. Local-disk
loss remains outside SQLite crash durability; journal backups are operational
work, not performed here. Long-running callbacks retain file ownership when stop
cannot join them; callers must not start a second owner.

## Cache compatibility follow-up

Durable factory mode also polls the existing cross-domain **cache only**. This
query cannot dispatch a settlement consumer. It reloads only snapshots younger
than300 seconds, carries their original age into the monotonic cache, and never
replaces a newer local signal with an older PG snapshot. Initial connect and
later read failures use the same reconnect loop. Start/stop and both outage
boundaries have a failing-then-passing threaded regression; a second regression
first reproduced the older-snapshot overwrite and now preserves the newer value.
The temporary-PG integration suite also covers cache SQL and freshness semantics.

The first broad gate reached **9,435 passed, 141 skipped** with2 failures, both
obsolete source-text assertions (exact anonymous factory call text and inline
side-known placement), plus **52 serial passed**. They now exercise actual
factory target ordering and the real unknown-side producer/validator path.
Those repaired paths plus journal/PG tests passed 225 tests.

## Independent review repairs (2026-09-17)

Raw independent review of `e75ed070`:
`/private/tmp/durable-delivery-weather-independent-review.md`.

- Required ledger or scoreboard construction/registration failure previously
  returned a usable bus with a permanently incomplete target snapshot. Two
  regressions reproduced both omissions. Factory startup now closes the journal
  and raises before any producer can admit work; a repaired subsequent startup
  can reclaim ownership.
- A forecast completion adapter previously accepted matching binary settlement
  without proving its admitted scalar persisted. Missing and conflicting scalar
  regressions both failed. Completion now reads all matching rows even after a
  positive update count, and requires settled state, matching outcome, and the
  admitted scalar when present. Missing/conflicting values keep ledger and scorer
  obligations pending; this slice does not overwrite conflicting historical data.

Weather target/source proof fields are a required composition check with the
provenance draft; this base predates their event/method signatures. Root owns that
composition and must extend this completion predicate to their proof fields.

Independent rereview of frozen source
`1f98f4d8f4012f1869749d5bcc9a7b9be226e484`:
`/private/tmp/durable-delivery-weather-independent-rereview.md`.
The reviewer reran both original probes and confirmed both P1 findings were
addressed. The cache-only lifecycle/reconnect delta had no new blocking finding.
Their independent bus/PG unit suite passed 77 tests in 9.44 seconds; raw output:
`/private/tmp/durable-weather-rereview-tests.log`.

## Final verification (2026-09-17)

Full `just pre-push` against `BASE_REF=ed809d8` on reviewed source
`1f98f4d8f4012f1869749d5bcc9a7b9be226e484` exited 0. Raw log:
`/private/tmp/durable-delivery-prepush-final.log`.

- Ruff and format checks passed; mypy passed all 10 changed source files.
- Changed-directory Python suite: **9,445 passed, 141 skipped**.
- Serial Python suite: **52 passed, 6 skipped**.
- Config, drift, migration safety, wiring, documentation and workflow checks
  passed; session-guard regression suite passed all 88 cases.
- OCaml build and test stage passed.

Hermetic PostgreSQL integration is opt-in and was run separately:
`SIBYL_TEST_EPHEMERAL_PG=1 PYTHONPATH=src
/Users/dro/rice/sibyl/.venv/bin/python -m pytest
tests/integration/test_durable_settlement_local_pg.py -o addopts='' -q`.
Result: **2 passed**. The full gate does not imply production database validation.

The final follow-up commit changes only this evidence and the completed plan;
the independently reviewed and fully gated source remains unchanged.
