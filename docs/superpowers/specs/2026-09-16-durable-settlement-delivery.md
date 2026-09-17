# Durable settlement delivery

The current factory writes anonymous failure-only snapshots; measurement failures leave no record.
PG publication acknowledges before persistence and replay broadcasts a capped global history.

## Contract

The factory uses a SQLite journal beside its existing retry JSONL. SQLite transactions with
`synchronous=FULL` commit the serialized event, fixed target identities and PG outbox together
before returning a publication receipt. Admission failures raise; no callback runs first.
A single owned journal has an exclusive process lock; sharing a path fails closed.
Stable scope is explicitly configurable and defaults to the domain set plus resolved installation
path. Stable consumer IDs name roles and domains, never Python class names. Changing scope
requires offline recovery review. Unknown targets and old JSONL bytes remain retained.

One worker dispatches pending target deliveries and acknowledges only completed callbacks.
A consumer may implement `on_settlement_durable`; failures raise and remain pending without
retry exhaustion. Main settlement and measurement targets remain separate. Ledger precedes
scoreboard within a settlement. The scoreboard's durable callback bypasses its volatile queue.
Receipts guarantee durable retry, not exactly-once effects: a crash after an effect but before
its receipt can repeat a callback. Stateful consumers must supply idempotent effects separately.

PG uses unique publication keys and explicit delivery_scope. Polling scans the scoped retained
stream in bounded pages and deduplicates against durable admitted keys; each scan starts at zero,
so a lower sequence ID committing after a higher ID is recovered on the next scan. This chooses
correctness over unsafe high-water cursors; retention/compaction needs a future explicit policy.
Factory durable buses do not start the legacy global LISTEN/replay receiver. Polling reconnects
both after initial connection failure and later failures and flushes the persisted outbox.
Legacy PG/JSONL rows without explicit scope/target metadata require offline operator mapping;
no class-name guessing or global broadcast is allowed.

## Verification

Use real SQLite restart/failure tests, targeted factory registration tests, and injected PG
transport tests for scoped paging, lower-ID late commit, duplicate publish and outages. No real
DB migrations, replay, deployments, services, training, orders or promotions are authorized.

## Existing cache compatibility

The relay separately polls latest cross-domain signal snapshots younger than300
seconds. These only populate the existing cache; they never enter settlement
fanout. Original age is preserved, newer local values win, and the same reconnect
loop heals initial connection and subsequent query failure.
