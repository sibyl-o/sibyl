# Local settlement restart recovery

Base: `aa27deea19b7a5e5491303a2b1885f2f8bed819f` (draft #2231).

## Confirmed defects

The baseline settlement/reentrancy suites pass (29 tests). Two new filesystem
regressions fail against that baseline:

- Process A publishes to a failing subscriber and writes one pending row.
  Process B opens the same file after A stops, then publishes an unrelated
  event. Process C finds no pending row: B replaced A's unresolved work with
  its own empty queue.
- Reading `replay_events()` returns the pending event and unlinks the file.
  A subsequent process sees no event, although no callback delivered it.

The startup scan only counts rows. Persistence stores a Python class name,
which cannot distinguish two instances or prove identity across restarts.
The replay reader therefore cannot safely target the original failed delivery.

## Bounded design

Add opt-in stable main-channel subscriber IDs and versioned delivery metadata.
Keep startup records in memory and in every subsequent disk snapshot until a
registered explicit ID claims them. Never infer identity from a class name or
broadcast a recovered event. Preserve malformed, unknown-version, other-channel,
and anonymous legacy records for inspection/manual recovery.

`replay_pending()` claims compatible targeted records after subscriptions are
registered, preserves retry attempts, and uses the existing callback-outside-lock
single drainer. Rows that cannot fit the bounded queue wait unclaimed. Duplicate
explicit IDs are rejected. `replay_events()` becomes nondestructive inspection.

An unreadable startup file disables snapshot replacement, preserving its bytes.
An atomic replacement failure leaves the prior snapshot intact and new pending
work in memory. `stats()` exposes `unclaimed_pending`, `persistence_failures`,
and `persistence_read_failed`; no durability claim is made for new work when a
write fails. The event decoder is shared between inspection and recovery; all
existing event fields and quantity coercion remain unchanged.

Independent review found a further blocker: the old permissive event decoder
accepted `outcome="false"` and a real `BayesianCalibrationTracker` treated that
truthy string as a win, then recovery acknowledged and deleted the malformed row.
A separate recovery validator now rejects invalid required scalars, probability
values outside finite `[0, 1]`, noninteger money, malformed present optional
fields, and naive timestamps before invoking a subscriber. Optional absent/null
fields and quantity's existing coercion remain supported. Inspection still uses
the historical decoder so legacy naive timestamps remain inspectable; inspection
is not delivery. Failed validation retains the original row, and a later valid
row can still be delivered.

## Limits

This is an opt-in local recovery API. PgEventBus delegation and factory
registration/activation remain unchanged. Existing anonymous callers retain
pending evidence but cannot automatically recover targeted deliveries.

One writer owns each persistence file. The queue remains best-effort, bounded,
and not fsync-backed. Existing overflow and exhausted-retry discard policies
remain. A crash after a callback side effect but before the snapshot can cause
repeat delivery: subscribers need idempotency. Fail-soft/deferred callbacks are
not observable failures. No services, DB access, migrations, broker state, or
live subscriptions are changed.

## Validation

Red evidence: `tests/unit/learning/test_settlement_restart.py` initially reports
two failures (`[]` where the original pending event is expected), with sockets
disabled. The complete preimplementation suite reports **23 failed**: the two
loss regressions, unreadable-file replacement, missing persistence failure
metrics, and absent stable-ID/recovery API. Baseline failure excerpts:

```text
test_restart_publish_preserves_unclaimed_pending_rows
E AssertionError: assert [] == [SettlementEvent(contract_id='pending', ...)]
test_inspecting_pending_events_does_not_acknowledge_delivery
E AssertionError: assert [] == [SettlementEvent(contract_id='pending', ...)]
test_unreadable_snapshot_is_not_replaced_by_new_publication
E AssertionError: assert b'' == b'\xffpending unreadable evidence\n'
```

The review repair adds a separate red cycle: **34 failed, 3 passed** before
validation, including the real calibration consumer where malformed string
`"false"` incorrectly incremented alpha. The repaired test proves only a valid
boolean `false` increments beta while the malformed row stays on disk.

After implementation, the focused bus/restart/reentrancy/PG serialization/MTM/
alpha-ledger suite reports **222 passed, 4 integration tests deselected**, with
sockets disabled. It covers targeted recovery, unchanged optional-field round
trips, retained compatibility records, repeated restart attempt budgets,
capacity deferral, reentrant/concurrent recovery, retained in-flight work, and
simulated atomic replacement failure. Ruff lint/format and diff whitespace pass.

Independent re-review of `7b8d29bb066f720b91bd9364cccefbb4dcb738ca`
closed the malformed-payload blocker with no remaining blocking findings.
The reviewer independently ran **90 bus/restart/reentrancy tests** and both
original real-calibration corruption probes: zero updates, exact raw retention,
one unclaimed row. A valid loss with omitted optional fields, a `-04:00`
timestamp, and legacy `quantity="unknown"` delivered once with `quantity=None`
and was acknowledged.

Full `just pre-push` against base
`aa27deea19b7a5e5491303a2b1885f2f8bed819f` passed at repaired source
`7b8d29bb066f720b91bd9364cccefbb4dcb738ca`: Ruff, changed-source mypy,
**2,227 learning tests plus 52 serial tests passed** (144 skipped), config/drift
checks, **90 session-guard assertions**, and OCaml build/test. The first sandboxed
run encountered the existing OCaml `sd_notify` temporary Unix socket bind
restriction (`EPERM`); the approved rerun passed, and the complete gate was run
again after the validation repair. No live service or DB was used.

Local execution log: `/private/tmp/settlement-restart-prepush-final.log`.
Verification-record commit `53e05da99611f4ba305c3c5a7c737a91671de618`
changes this evidence and the completed plan only.

## Composition follow-up: legitimate unknown-side settlements

Composition review found an overly strict recovery check on a valid producer
shape: when a checkpoint lacks the side and inference cannot recover it,
`LiveTrader._settle_expired` publishes `side=""`, `side_known=False` so counting
consumers retain realized P&L. The validator previously retained this legitimate
event indefinitely. This is separate from the malformed-scalar corruption fix.

The side check now accepts the exact empty string only with an explicit boolean
`side_known=False`. Known-side blanks, omitted/null/string/numeric markers,
whitespace-only sides, and non-string sides stay pending. All other scalar
validation is unchanged. The regression uses the real LiveTrader inference
helper with a non-KX binary token/domain crypto, then persists and recovers the
resulting producer shape: the counting target receives the negative P&L once,
while a real BayesianCalibrationTracker skips the unknown-side observation.

Red evidence: one valid-shape regression failed with zero recovered deliveries;
seven malformed-side cases passed. The repaired focused suite, including the
existing producer-side tests, reports **247 passed, 4 integration deselected**.
The helper's stale docstring claiming the caller skips publication is corrected;
LiveTrader behavior is unchanged.

Independent re-review of `82a21f3fb1539aaec68d4d4c67ad7d00faa872ee`
closed this compatibility finding with **98 focused tests passed** and no new
blocking findings. The reviewer also exercised the actual
`LiveTrader._settle_expired` producer using local broker/PnL fixtures, a non-KX
crypto token, and a signal registry entry missing its side. After restart, the
counting target received the emitted `side=""`, `side_known=False`, PnL −10¢
event exactly once in the tested repeated-replay sequence; calibration had zero
updates, zero rows remained unclaimed, and the file was acknowledged.

The complete `just pre-push` gate passed again on that source checkpoint against
the same prior-draft base: **4,457 execution/learning tests plus 52 serial tests
passed** (144 skipped), Ruff, mypy for both affected source files, all repository
checks, 90 session-guard assertions, and OCaml build/test. Local execution log:
`/private/tmp/settlement-restart-prepush-side.log`. The final follow-up commit
records only this verification evidence and the completed plan.
