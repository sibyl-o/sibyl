# Local settlement retry follow-up

Successor to draft #2218. No services, databases, broker state or live consumers
were changed. This patch fixes local bus concurrency without enabling remote PG
receiving or changing the event schema.

## Confirmed defect and correction

`publish()` called retry subscribers while holding the bus's nonreentrant lock.
A retry callback calling `stats()` or publishing another event deadlocked.
Slow retry callbacks also blocked unrelated publishers. Three new regressions
failed against the prior implementation and pass after the correction.

The bus claims a retry batch under its lock, then releases the lock before
invoking callbacks. A single-drainer flag prevents nested/concurrent publication
from redelivering the claimed batch. Each callback outcome is reconciled under
the lock. Unfinished deliveries stay in persistence snapshots; a concurrent
publisher cannot erase them merely because they have left the waiting queue.
Snapshot generation and file replacement are serialized within this bus
instance, preventing stale snapshot overwrites and temporary-file races.

The original retry count, bounded waiting queue and overflow policy remain.
`stats()` now includes the number of in-flight retries. A subscriber exception
still cannot block delivery to its siblings.

## Verification

Focused bus/PG serialization/correlation round-trip suite: **96 passed** with
sockets disabled, including real threads and filesystem snapshots. The new
tests cover statistics reentry, nested publication, concurrent delivery while a
retry is blocked, retained in-flight persistence and exactly one requeued
record after another failure. Independent review and broader pre-push results
are recorded in the draft PR.

## Remaining delivery gaps

This is not a startup outbox: legacy persisted rows are not reattached to a
stable subscriber identity, the old replay helper clears on read, and a new
process can overwrite old pending rows. Multiple bus instances must not share
one persistence file. The local queue is still best-effort, bounded, and not
fsync-backed; a callback can perform a side effect before a crash/retry, so
consumers need idempotency. Fail-soft subscribers and deferred worker failures
remain invisible to this exception-based retry mechanism. PG listener scoping,
reconnect cursors, publication outbox and crash-durable measurement work are
separate, unactivated follow-ups.
