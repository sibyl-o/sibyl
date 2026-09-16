# Settlement retry reentrancy

## Problem and contract

`SettlementBus.publish` drains retries while holding a nonreentrant lock.
A retry callback that asks for `stats()` or publishes another settlement blocks
forever. Claim a bounded retry batch under the lock, call subscribers outside it,
and reconcile each result under the lock. Permit only one active retry drainer.

Keep claimed but unfinished deliveries in persistence snapshots until their
callback completes. Serialize snapshot generation and replacement so concurrent
publishers cannot race a fixed temporary file or overwrite newer queue state.
Preserve subscriber exception isolation and the existing retry/overflow limits.

This does not activate PG receiving, guarantee exactly-once delivery, rehydrate
subscriber identities after restart, or make fail-soft subscribers acknowledge
their own internal failures. Those need separate scoped delivery contracts.
