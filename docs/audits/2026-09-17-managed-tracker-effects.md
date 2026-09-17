# Managed local tracker effects — 2026-09-17

## Scope and result

`PerModelTracker` can use an explicitly owned SQLite state store. For an admitted
canonical operation, the domain counters and applied-operation receipt commit in
one transaction. A crash after that commit but before the settlement bus receipt
leaves delivery pending; retry reads the applied receipt and does not increment
again. This is local effect idempotency, not an exactly-once delivery claim.

The preceding context commit is `9e14178f40fe40b16722c316d4e315f2495e942d`.
It supplies immutable dispatch identity from the persisted journal. The producer's
model identity is attribution only. Recipient generation remains `None`; this
slice does not isolate model replacement or change domain aggregation.

## Identity and ownership

- Effect identity: `(owner, scope, event_key, channel, target_id)` plus an exact
  SHA-256 digest of the persisted canonical JSON payload. A reused identity with a
  different digest raises; its bus obligation remains pending.
- Owner: the existing sorted domain-set key used by factory JSON persistence.
  Multiple books with this owner continue contributing to one domain aggregate.
  Separate book scopes contribute separately even when contract/time coincide.
- `effects.sqlite` sits beside the owner's legacy JSON path. A unique owner/path
  mapping prevents two claimed owners from representing the same legacy file.
  `BEGIN IMMEDIATE`, WAL and FULL synchronous writes serialize local processes.
- A managed fold hydrates a private candidate from current committed state and
  bypasses the legacy weak contract/time seen set. It saves state and the exact
  operation receipt together. A failed transaction leaves both unchanged.
- Unknown-side settlements still count known money and exclude probability
  statistics. Advisory alert delivery remains outside the transaction and may be
  lost after commit; this work does not make alerts a durable effect.

## Runtime selection and visible holds

Factory defaults without an existing claim preserve `legacy_at_least_once`.
Explicit `SIBYL_MODEL_TRACKER_MODE=managed` registers a managed owner, initially
`held_baseline_required`. Once claimed, later default-mode factories join that
owner, including its held state. No anonymous JSON fallback or silent subscriber
omission is permitted. Invalid mode or unreadable claim storage fails setup.

An already-created tracker checks for a new managed claim before callbacks and
queries. Updated legacy writers and claim registration share a per-owner file
lock; an anonymous save after the claim raises. Standalone `load`, query methods,
and the actual walk-forward snapshot script read committed managed state. Held
or unreadable managed state never falls back to a stale JSON mirror. Snapshot
returns nonzero for held owners or an unreadable store.

`BaselineRequired` identifies missing baseline/classification evidence. SQLite
busy, corruption, payload conflict and invalid-state errors remain distinct
errors; the bus keeps their obligations pending. Managed status is
`managed_ready` for an explicitly empty owner or `managed_classified_only` for a
classified baseline. The latter status is not an unrestricted cutover claim.

## Offline baseline contract

Factory never imports or guesses existing history. The standalone tool supports
read-only planning and a separate explicit import. The following are syntax
examples with disposable paths, not instructions executed on production state:

```sh
python scripts/tracker_effect_baseline.py plan \
  --owner weather --legacy /private/tmp/example-tracker/weather.json \
  --journal /private/tmp/example-tracker/journal.sqlite \
  --output /private/tmp/example-tracker/reviewed-plan.json
python scripts/tracker_effect_baseline.py import \
  --store /private/tmp/example-tracker/effects.sqlite \
  --manifest /private/tmp/example-tracker/reviewed-plan.json
```

Planning reads only the provided paths and creates a new output manifest with an
exclusive create. Each exact historical operation starts `unknown`. Import checks
schema, source bytes/digest, journal inventory/digest, operation identity/payload,
and explicit classification. It validates the baseline's metric structure before
claiming it. Source bytes are rechecked after ownership claim. No source file is
rewritten or removed.

- **Included:** operator evidence says this exact effect is already in the supplied
  baseline. Import records an applied receipt without folding it again.
- **Excluded:** operator evidence says this exact effect is absent. Delivery may
  fold it once and persist an applied receipt.
- **Unknown:** delivery stays pending. Unlisted keys also stay pending for a
  classified owner, including future keys and late historical PG recovery.

Reimport may classify unknown keys, but cannot replace accumulated state, change
an already-known decision, or erase an applied receipt. Neither weak seen keys,
row IDs, import time nor prediction-ID similarity establishes inclusion.

An `empty` manifest requires absent legacy JSON and zero events in **every supplied
journal**, including events without a tracker target. Import validates that
condition again. The operator must supply a complete, quiescent inventory and
establish that the owner has no other prior state or pending historical delivery.
A finite local inventory cannot establish absence of unseen remote PG history.
Therefore there is no automatic factory empty initialization and no automatic
legacy cutover. Baseline activation across existing histories remains an open
evidence task; an unknown history should use the classified/held path.

## Verification

Focused checks use temporary SQLite stores, actual `DurableSettlementBus`, and
child Python processes only. They exercise:

- two simultaneous book processes, same-operation duplicate processes, and shared
  reader freshness;
- child `os._exit(71)` immediately after effect commit before bus receipt, followed
  by restart/replay with unchanged counters;
- payload conflict, locked-store failure then successful retry, unknown-side money,
  exact baseline decisions, unknown late history, reimport preservation, malformed
  baseline refusal and source/inventory mismatch;
- actual factory explicit/default/held selection, actual snapshot/load readers,
  already-running legacy claim adoption and interprocess claim/write exclusion;
- the existing tracker, durable-effect receipts, context, bus and snapshot suites.

Final focused result: **111 passed in 9.33s**. Mypy passed for seven source
files; Ruff check and format passed for nine Python files.

Evidence logs are under `/private/tmp/managed-tracker-*.log`. Expected red probes
include `red`, `claim-red`, `empty-red`, `validation-red`, and `load-red`; final
focused results are in `focused-final`, types in `mypy`, formatting/lint in `lint`.
No broad old-base suite ran here. Root owns combined verification with the IPC test
seal. No live DB, network settlement, production import, deployment, training or
promotion occurred.

## Remaining limitations

- Legacy mode remains at-least-once with its prior file/weak-key limitations.
- Old binaries that do not honor managed ownership must not run as concurrent
  writers during an operational cutover. No rollout was performed here.
- SQLite coordination is for processes sharing this local filesystem. There is no
  cross-machine state-replication claim.
- Recipient/model-generation isolation, calibration/lessons and other subscriber
  transactional effects remain separate work.
- Shared domain-set ownership preserves existing aggregation. Snapshot's existing
  first-owner-per-domain/week policy is preserved; this does not redesign that
  aggregation.
