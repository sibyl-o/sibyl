# Settlement effect persistence receipts

Bounded follow-up to proof delivery, base
`da1ae4e969b0ac17bfd3d55f92729e99c26d1034` (#2260). Scope is truthful callback
completion for persistence failures in three existing production consumers.
No migration, production state change, deployment or training is part of this work.

## Receipt behavior

Factory already registers these subscriber objects under `model-tracker/v1`,
`calibration/v1` and `lessons-writeback/v1`. The existing durable bus selects their
new `on_settlement_durable` methods automatically. No new optional factory setting
or unused adapter is introduced. False results and raised errors retain the
original durable obligation; the bus retries it.

- **PerModelTracker:** deep-copy metrics and copy the seen set, fold into the
  candidate, save metrics and seen keys together, then publish the candidate to
  live readers. Save failure leaves live state and the previous file unchanged.
  Unknown-side settlements still persist realized P&L without inventing probability
  statistics. Missing persistence configuration or unreadable prior state stays
  pending. Repairing the prior file permits retry. Existing accuracy alerts run
  after a successful new scoreable update; alert delivery remains advisory.
- **PersistentCalibrationSubscriber:** deep-copy the tracker, including nested
  bucket counters, update and save the candidate, then replace the model's tracker.
  A failed save cannot increment the live tracker or poison retry. Model resolution
  errors, missing configured plugins and unreadable prior files stay pending.
  A model that explicitly has no calibration tracker is an unsupported-model skip;
  unknown-side events cannot supply calibration observations. These two terminal
  skip reasons have separate in-memory `durable_skips` counters.
- **LessonsWritebackSubscriber:** missing store or failed write returns false.
  Success follows `LessonsStore.write`, which returns after its PG transaction
  commits. An absolute P&L at or below the configured threshold is an explicit,
  counted skip. Vector indexing remains the store's best-effort sidecar.

Legacy `on_settlement` behavior remains fail soft. Model tracker and calibration
JSON saves now use the existing atomic file writer (unique temporary file,
file fsync, rename). The helper's directory fsync is best effort; this slice does
not strengthen its power-loss guarantees on filesystems refusing directory sync.

## Validation

The first real-bus regression run failed all ten tests: swallowed save errors
completed journal rows and the explicit skip counters did not exist. Tests use
actual SQLite delivery journals, actual temporary JSON files, injected atomic
rename failures, and a temporary transactional SQLite lessons store whose failed
write rolls back. No existing database or network service is contacted.

Coverage includes failed write then same-event retry within a process and after
journal/subscriber restart, unchanged nested calibration buckets on failure,
preserved previous file contents, unknown-side money, corrupt-file recovery,
model loading failure versus unsupported model, lesson rollback/restart and
threshold skip. A separate red regression protects advisory accuracy alerts in
durable mode. Exact verification evidence is recorded below after the final run.

## Explicit remaining gaps

Completion is **at least once**, not exactly once. Lessons and calibration have no
transactional applied-event identity: a crash after effect commit but before the
bus receipt can duplicate an effect. Model tracker retains its older
`contract_id|settled_at` dedup key and serializes it with state, but that key is
weaker than the scoped delivery identity; historical collisions are not repaired.

Atomic replacement does not arbitrate concurrent readers/writers. Two books can
still overwrite shared tracker/calibration paths. Recipient model generations
are not bound to pending callbacks, so replacing a model during delayed delivery
still needs an explicit policy. A legacy fail-soft caller can still mutate live
state before its own failed persistence. This repair governs the durable path;
it does not make mixed legacy/durable multiwriter use safe.

Factory optional-consumer construction failures, anomalous/research ticket
receipts, Bayesian/selector state, derived-event outboxes and drift/refit
persistence remain separate audit groups. Calibration's legacy constructor may
expose an empty in-memory fallback after a corrupt load; durable completion now
refuses to overwrite that unreadable history, but inference fallback policy is
unchanged. Skip counters are operational counters, not persistent audit rows.

## Frozen verification evidence

- Focused subscriber and durable-bus modules: **111 passed** in 5.97 seconds.
  Raw log: `/private/tmp/durable-effects-final.log`.
- Ruff check and format check passed all five changed Python files.
- Mypy passed all four changed source files:
  `/private/tmp/durable-effects-mypy.log`.
- Red evidence: `/private/tmp/durable-effects-red.log` (10 failures), and
  `/private/tmp/durable-effects-alert-red.log` (missing durable advisory alert).
- No broad suite on this older base. Root owns full verification in the composed
  tree containing #2255's temporary-IPC test seal and independent review.
